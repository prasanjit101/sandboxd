"""Deep Agents (LangGraph) backend: its shell and file tools then run in the sandbox.

    with Sandbox(allow="packages") as box:
        agent = create_deep_agent(model=..., backend=sandboxd_backend(box))
"""
from deepagents.backends import CompositeBackend
from deepagents.backends.protocol import ExecuteResponse, FileDownloadResponse, FileUploadResponse
from deepagents.backends.sandbox import BaseSandbox

from sandboxd import Sandbox, SandboxError


class _Backend(BaseSandbox):
    def __init__(self, sandbox: Sandbox):
        self.sandbox = sandbox

    @property
    def id(self):
        return self.sandbox.id

    def execute(self, command, *, timeout=None):
        r = self.sandbox.run("exec 2>&1\n" + command, timeout_s=timeout or 600)
        if r.exit_code is None:
            return ExecuteResponse(r.stdout + "\n[stopped: timeout]", 124, r.truncated)
        return ExecuteResponse(r.stdout + r.stderr, r.exit_code, r.truncated)

    def upload_files(self, files):
        def upload(path, data):
            try:
                self.sandbox.write(path, data)
            except SandboxError as e:
                return FileUploadResponse(path, str(e))
            return FileUploadResponse(path)

        return [upload(*f) for f in files]

    def download_files(self, paths):
        def download(path):
            try:
                return FileDownloadResponse(path, self.sandbox.read(path))
            except SandboxError as e:
                return FileDownloadResponse(path, error="file_not_found" if "FileNotFoundError" in str(e) else str(e))

        return [download(p) for p in paths]


def sandboxd_backend(sandbox: Sandbox):
    # Deep Agents puts long outputs and old messages in "/" by default, which only root may write to.
    return CompositeBackend(_Backend(sandbox), {}, artifacts_root="/home/user/.deepagents")
