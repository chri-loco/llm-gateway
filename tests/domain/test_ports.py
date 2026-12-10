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


def test_governance_implementations_satisfy_the_ports():
    from app.domain.ports import AccessEvents, KeyStore, RateLimiter, SpendStore
    from app.infra.key_repository import SqlKeyStore
    from app.infra.redis_ratelimit import RedisRateLimiter
    from app.infra.spend import RedisSpendStore
    from app.infra.telemetry import OtelAccessMetrics

    class Redis:
        def register_script(self, source):
            return None

    assert isinstance(SqlKeyStore(engine=None), KeyStore)
    assert isinstance(RedisRateLimiter(Redis()), RateLimiter)
    spend = RedisSpendStore(Redis())
    assert isinstance(spend, SpendStore) and isinstance(spend, UsageSink)

    class Meter:
        def create_counter(self, *args, **kwargs):
            return None

    assert isinstance(OtelAccessMetrics(Meter()), AccessEvents)


def test_router_and_cascade_satisfy_targeted_provider():
    from app.domain.ports import ChatProvider, TargetedProvider
    from app.domain.resilience import RetryPolicy, Target
    from app.services.cascade import CascadeProvider
    from app.services.router import ProviderRouter

    router = ProviderRouter({"p": FakeProvider()}, "p", {}, RetryPolicy())
    assert isinstance(router, TargetedProvider)
    cascade = CascadeProvider(
        router, "auto", Target(provider="p", model="s"), Target(provider="p", model="l"), 10
    )
    assert isinstance(cascade, ChatProvider)


def test_batch_usage_sink_needs_record_many():
    from app.domain.ports import BatchUsageSink
    from app.infra.spend import RedisSpendStore
    from app.infra.usage_repository import SqlUsageRepository

    class Redis:
        def register_script(self, source):
            return None

    assert isinstance(SqlUsageRepository(engine=None), BatchUsageSink)
    assert isinstance(RedisSpendStore(Redis()), BatchUsageSink)
    assert not isinstance(FakeSink(), BatchUsageSink)
