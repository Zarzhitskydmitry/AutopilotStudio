"""Add read-access fixtures to the product LPAC launcher."""

from autopilot_studio._appcontainer_win32 import Container as WorkerContainer
from autopilot_studio._appcontainer_win32 import _acl
from autopilot_studio._appcontainer_win32 import _token as _token


class Container(WorkerContainer):
    def __init__(self) -> None:
        super().__init__()
        try:
            (self.root / "probe-control").write_bytes(b"control")
            denial = self.root / "probe-denied"
            denial.write_bytes(b"denied")
            _acl(denial, "S-1-15-2-1", directory=False)  # ALL APPLICATION PACKAGES
        except BaseException:
            self.close()
            raise
