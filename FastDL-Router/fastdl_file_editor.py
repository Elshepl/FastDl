"""Optional bounded reads for the File Manager text editor."""

import base64
import os

from fastdl_files import FileError, _upload_revision


class Addon:
    assets = {"fastdl_file_editor.css": "text/css", "fastdl_editor_code.js": "text/javascript"}

    def handle(self, files, operation, body):
        if operation != "read":
            raise FileError("Unknown editor action.", 404)
        with files._scoped_volume(body.get("scope")) as (storage, volume):
            with files._open_regular(storage, volume, body) as (fd, before):
                if before.st_size > 1024 * 1024:
                    raise FileError("This editor supports text files up to 1 MiB.", 413)
                with os.fdopen(fd, "rb", closefd=False) as file:
                    data = file.read(before.st_size + 1)
                revision = _upload_revision(before)
                if len(data) != before.st_size or revision != _upload_revision(os.fstat(fd)):
                    raise FileError("The file changed. Refresh and open it again.", 409)
        return {"ok": True, "bytes": base64.b64encode(data).decode("ascii"), "revision": revision}
