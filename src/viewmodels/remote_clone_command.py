"""Run a server-side clone in the source session's mutation queue."""
from __future__ import annotations

from dataclasses import dataclass, field

from src.core.remote.clone import clone_on_server
from src.core.remote.target import SshTarget
from src.core.remote.transport import SshTransport
from src.viewmodels.git_command import GitCommand


@dataclass
class RemoteCloneCommand(GitCommand):
    background = True

    target: SshTarget
    remote_path: str
    url: str = field(repr=False)
    call_timeout: int
    op_timeout: int
    control_master: bool

    # Cloning elsewhere does not change the source checkout or its history.
    is_noop = True

    @property
    def name(self) -> str:
        return f"Clone on {self.target.destination}"

    def execute(self) -> None:
        with SshTransport(self.target, control_master=self.control_master) as transport:
            clone_on_server(
                transport, self.remote_path, self.url,
                call_timeout=self.call_timeout, op_timeout=self.op_timeout,
            )

    def undo(self) -> None:
        """Never delete a server directory through Undo."""
