//! Native PII masking engine for llm-gateway.
//!
//! The Python implementation (`app/domain/pii.py`) is the reference: this crate receives the same
//! regular expressions from it at start-up and reproduces its semantics exactly (detectors applied
//! one after the other, each on the output of the previous one; the same placeholder for the same
//! value; validators with the same rules). Only the engine is native: `fancy-regex` keeps Python's
//! backtracking semantics for lookarounds and hands the rest to the linear-time `regex` crate, and
//! no Python callback runs per match.
//!
//! Patterns with lookarounds run in fancy-regex's backtracking VM, which is no faster than Python's
//! `re` when it tries every position of a long text. For those detectors Python also sends a
//! `charset` (every character a match can contain) and a `min_len`: the linear `regex` crate finds
//! the maximal runs of `charset` characters that are at least `min_len` long, and the
//! backtracking matcher only sees each remaining run plus one character of context on each side
//! (lookarounds here look at a single character). Every match lies inside such a run, so the result
//! is the same as a scan of the whole text.

mod digits;

use std::collections::HashMap;
use std::sync::Arc;

use aho_corasick::{AhoCorasick, MatchKind};
use fancy_regex::Regex;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;

/// Value (0-9) of a Unicode decimal digit, like Python's `int(c)` for a `\d` character.
fn digit_value(c: char) -> Option<u32> {
    let cp = c as u32;
    let i = digits::DIGIT_ZEROS.partition_point(|&zero| zero <= cp);
    if i == 0 {
        return None;
    }
    let offset = cp - digits::DIGIT_ZEROS[i - 1];
    (offset < 10).then_some(offset)
}

/// Luhn checksum of the digits in `value` (`app.domain.pii.luhn_valid`).
fn luhn_valid(value: &str) -> bool {
    let digits: Vec<u32> = value.chars().filter_map(digit_value).collect();
    let mut total = 0;
    for (i, &d) in digits.iter().rev().enumerate() {
        let mut d = d;
        if i % 2 == 1 {
            d *= 2;
            if d > 9 {
                d -= 9;
            }
        }
        total += d;
    }
    !digits.is_empty() && total % 10 == 0
}

/// ISO 13616 mod-97 check (`app.domain.pii.iban_valid`), computed without big integers.
fn iban_valid(value: &str) -> bool {
    let compact: Vec<char> = value
        .chars()
        .filter(|&c| c != ' ')
        .map(|c| c.to_ascii_uppercase())
        .collect();
    if !(15..=34).contains(&compact.len()) {
        return false;
    }
    let mut rem: u32 = 0;
    for &c in compact[4..].iter().chain(compact[..4].iter()) {
        let v = match digit_value(c) {
            Some(d) => d,
            None if c.is_ascii_uppercase() => c as u32 - 'A' as u32 + 10,
            None => return false,
        };
        rem = if v < 10 {
            (rem * 10 + v) % 97
        } else {
            (rem * 100 + v) % 97
        };
    }
    rem == 1
}

/// Phone numbers have 8 to 15 digits (`app.domain.pii.phone_digits_ok`).
fn phone_digits_ok(value: &str) -> bool {
    let n = value.chars().filter(|&c| digit_value(c).is_some()).count();
    (8..=15).contains(&n)
}

type Validator = fn(&str) -> bool;

/// `(kind, pattern, validator name, charset, min_len)`, as built by `app/infra/native.py`.
type DetectorSpec = (String, String, Option<String>, Option<String>, usize);

fn validator(name: Option<&str>) -> PyResult<Option<Validator>> {
    match name {
        None => Ok(None),
        Some("luhn") => Ok(Some(luhn_valid)),
        Some("iban") => Ok(Some(iban_valid)),
        Some("phone_digits") => Ok(Some(phone_digits_ok)),
        Some(other) => Err(PyValueError::new_err(format!(
            "unknown validator {other:?}"
        ))),
    }
}

struct Detector {
    kind: String,
    pattern: Regex,
    validate: Option<Validator>,
    /// Maximal runs of the detector's charset that are at least `min_len` characters long.
    runs: Option<regex::Regex>,
}

impl Detector {
    /// Byte spans `(start, end)` of the matches of this detector in `text`, in order.
    fn find_all(&self, text: &str) -> Result<Vec<(usize, usize)>, fancy_regex::Error> {
        let mut spans = Vec::new();
        let Some(runs) = &self.runs else {
            for found in self.pattern.find_iter(text) {
                let found = found?;
                spans.push((found.start(), found.end()));
            }
            return Ok(spans);
        };
        for run in runs.find_iter(text) {
            let lo = text[..run.start()]
                .char_indices()
                .next_back()
                .map_or(0, |(i, _)| i);
            let hi = text[run.end()..]
                .chars()
                .next()
                .map_or(run.end(), |c| run.end() + c.len_utf8());
            for found in self.pattern.find_iter(&text[lo..hi]) {
                let found = found?;
                spans.push((lo + found.start(), lo + found.end()));
            }
        }
        Ok(spans)
    }
}

/// Compiled detectors, built once at start-up; creates one vault per request.
#[pyclass(frozen)]
struct PiiEngine {
    detectors: Arc<Vec<Detector>>,
}

#[pymethods]
impl PiiEngine {
    /// Compile `(kind, pattern, validator, charset, min_len)` detectors, in the order applied.
    #[new]
    fn new(detectors: Vec<DetectorSpec>) -> PyResult<Self> {
        let compiled = detectors
            .into_iter()
            .map(|(kind, pattern, validate, charset, min_len)| {
                let invalid = |e: String| PyValueError::new_err(format!("{kind}: {e}"));
                let regex = Regex::new(&pattern).map_err(|e| invalid(e.to_string()))?;
                let runs = charset
                    .map(|class| regex::Regex::new(&format!("{class}{{{min_len},}}")))
                    .transpose()
                    .map_err(|e| invalid(e.to_string()))?;
                let validate = validator(validate.as_deref())?;
                Ok(Detector {
                    kind,
                    pattern: regex,
                    validate,
                    runs,
                })
            })
            .collect::<PyResult<Vec<_>>>()?;
        Ok(Self {
            detectors: Arc::new(compiled),
        })
    }

    /// A new, empty vault for one request.
    fn vault(&self) -> NativeVault {
        NativeVault {
            detectors: Arc::clone(&self.detectors),
            by_value: HashMap::new(),
            by_placeholder: Vec::new(),
            counts: HashMap::new(),
        }
    }
}

/// Placeholder <-> value mapping for one request (`app.domain.pii.PiiVault`).
#[pyclass]
struct NativeVault {
    detectors: Arc<Vec<Detector>>,
    by_value: HashMap<String, String>,
    by_placeholder: Vec<(String, String)>,
    counts: HashMap<String, u32>,
}

impl NativeVault {
    fn placeholder(&mut self, kind: &str, value: &str) -> String {
        if let Some(existing) = self.by_value.get(value) {
            return existing.clone();
        }
        let count = self.counts.entry(kind.to_owned()).or_insert(0);
        *count += 1;
        let placeholder = format!("[{kind}_{count}]");
        self.by_value.insert(value.to_owned(), placeholder.clone());
        self.by_placeholder
            .push((placeholder.clone(), value.to_owned()));
        placeholder
    }

    fn mask_text(&mut self, text: &str) -> Result<String, fancy_regex::Error> {
        let detectors = Arc::clone(&self.detectors);
        let mut current = text.to_owned();
        for detector in detectors.iter() {
            let mut out = String::with_capacity(current.len());
            let mut last = 0;
            for (start, end) in detector.find_all(&current)? {
                let value = &current[start..end];
                if detector.validate.is_some_and(|ok| !ok(value)) {
                    continue;
                }
                out.push_str(&current[last..start]);
                out.push_str(&self.placeholder(&detector.kind, value));
                last = end;
            }
            if last > 0 {
                out.push_str(&current[last..]);
                current = out;
            }
        }
        Ok(current)
    }
}

#[pymethods]
impl NativeVault {
    /// Distinct values masked so far.
    #[getter]
    fn entities(&self) -> usize {
        self.by_placeholder.len()
    }

    /// Masked values per detector kind, e.g. `{"EMAIL": 2}`.
    #[getter]
    fn counts(&self) -> HashMap<String, u32> {
        self.counts.clone()
    }

    /// Replace every detected value with its placeholder.
    fn mask(&mut self, text: &str) -> PyResult<String> {
        self.mask_text(text)
            .map_err(|e| PyRuntimeError::new_err(format!("PII scan failed: {e}")))
    }

    /// Put the original values back.
    fn unmask(&self, text: &str) -> PyResult<String> {
        if self.by_placeholder.is_empty() {
            return Ok(text.to_owned());
        }
        let (placeholders, values): (Vec<&str>, Vec<&str>) = self
            .by_placeholder
            .iter()
            .map(|(p, v)| (p.as_str(), v.as_str()))
            .unzip();
        let matcher = AhoCorasick::builder()
            .match_kind(MatchKind::LeftmostFirst)
            .build(&placeholders)
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        Ok(matcher.replace_all(text, &values))
    }
}

/// Exposed for the parity test of the digit table.
#[pyfunction]
fn digit_value_of(c: char) -> Option<u32> {
    digit_value(c)
}

#[pymodule]
fn llmgw_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PiiEngine>()?;
    m.add_class::<NativeVault>()?;
    m.add_function(wrap_pyfunction!(digit_value_of, m)?)?;
    Ok(())
}
