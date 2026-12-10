from app.domain.cache import Verification
from app.domain.chat import ChatCompletionRequest, ProviderReply
from app.domain.ports import ChatProvider, Embedder, HitVerifier, ResponseCache, UsageSink
from app.domain.usage import UsageRecord


class FakeProvider:
    @property
    def name(self) -> str:
        return "fake"

    async def complete(self, request: ChatCompletionRequest) -> ProviderReply:
        return ProviderReply(provider=self.name, status_code=200, body={})


class FakeSink:
    async def record(self, record: UsageRecord) -> None:
        return None


class FakeEmbedder:
    @property
    def dimensions(self) -> int:
        return 2

    async def embed(self, text):
        return [1.0, 0.0]


class FakeCache:
    async def get_exact(self, key):
        return None

    async def find_similar(self, scope, vector, min_similarity):
        return None

    async def store(self, key, scope, body, semantic):
        return None


class FakeVerifier:
    async def verify(self, cached_text, text):
        return Verification(same_answer=True, model="m")


def test_fakes_satisfy_the_ports():
    assert isinstance(FakeProvider(), ChatProvider)
    assert isinstance(FakeSink(), UsageSink)
    assert isinstance(FakeEmbedder(), Embedder)
    assert isinstance(FakeCache(), ResponseCache)
    assert isinstance(FakeVerifier(), HitVerifier)


def test_objects_missing_methods_do_not_satisfy_the_ports():
    assert not isinstance(object(), ChatProvider)
    assert not isinstance(object(), UsageSink)
    assert not isinstance(object(), Embedder)
    assert not isinstance(object(), ResponseCache)
    assert not isinstance(object(), HitVerifier)
