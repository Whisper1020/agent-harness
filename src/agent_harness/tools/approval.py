import asyncio
from dataclasses import dataclass
from uuid import uuid4


@dataclass(frozen=True)
class Approval:
    id: str
    call_id: str
    name: str
    cwd: str
    operation: str
    preview: str


class ApprovalBroker:
    def __init__(self, timeout=60):
        self.timeout = timeout
        self.pending = {}

    async def request(self, call_id, name, cwd, operation, preview, notify):
        request = Approval(str(uuid4()), call_id, name, str(cwd), operation, preview)
        future = asyncio.get_running_loop().create_future()
        self.pending[request.id] = (request, future)
        status = "cancelled"
        try:
            notify(request, "requested")
            try:
                async with asyncio.timeout(self.timeout):
                    allowed = await future
            except TimeoutError:
                status = "expired"
                return False
            status = "approved" if allowed else "denied"
            return allowed
        finally:
            self.pending.pop(request.id, None)
            future.cancel()
            notify(request, status)

    def resolve(self, request_id, allowed):
        entry = self.pending.get(request_id)
        if not entry or entry[1].done() or type(allowed) is not bool:
            return False
        entry[1].set_result(allowed)
        return True
