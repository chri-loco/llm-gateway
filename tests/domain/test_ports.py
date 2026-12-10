from app.domain.chat import ChatCompletionRequest, ProviderReply
from app.domain.ports import ChatProvider, UsageSink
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


def test_fakes_satisfy_the_ports():
    assert isinstance(FakeProvider(), ChatProvider)
    assert isinstance(FakeSink(), UsageSink)


def test_objects_missing_methods_do_not_satisfy_the_ports():
    assert not isinstance(object(), ChatProvider)
    assert not isinstance(object(), UsageSink)
