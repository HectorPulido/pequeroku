"""Publish a staged JSON file on the guest only if its previous content still matches."""

from hashlib import sha256
import posixpath
import shlex
from uuid import uuid4

from vm_manager.vm_client import VMFile, VMUploadFiles


class StorageError(Exception):
    """The VM could not confirm a read or write."""


def digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def upload(client, cid, path, text):
    response = client.upload_files(
        cid,
        VMUploadFiles(dest_path="/", clean=False, files=[VMFile(path=path, text=text)]),
    )
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise StorageError("The VM did not confirm the file upload.")


def publish(client, cid, path, text, previous):
    """Stage beside the destination. A missing read may create, never replace.

    Only filenames and checksums cross the shell boundary. The guest's Debian
    utilities handle locking and atomic rename. No lock spans a model request.
    """
    staged = f"{path}.{uuid4().hex}.tmp"
    upload(client, cid, staged, text)
    directory = shlex.quote(posixpath.dirname(path))
    commit = (
        'ln "$tmp" "$dest"'
        if previous is None
        else (
            f'test "$(sha256sum < "$dest" | cut -d " " -f1)" = {shlex.quote(previous)} && mv -f "$tmp" "$dest"'
        )
    )
    command = f"""tmp={shlex.quote(staged)}
dest={shlex.quote(path)}
trap 'rm -f "$tmp"' EXIT
exec 9<{directory}
flock -n 9 && test ! -d "$dest" && {commit} && echo saved"""
    result = client.execute_sh(cid, command)
    if (
        not isinstance(result, dict)
        or not result.get("ok")
        or result.get("exit_code") not in (None, 0)
        or str(result.get("stdout", "")).strip() != "saved"
    ):
        raise StorageError(
            "Save not confirmed. Reload the conversation before retrying."
        )
    return digest(text)
