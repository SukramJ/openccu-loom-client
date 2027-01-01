# SPDX-License-Identifier: MIT
# Copyright (C) 2026 SukramJ.

"""
CCU backup REST operations (``/backups``).

The daemon drives the CCU's Rega ``create_backup_start`` and stores the
resulting ``.sbk`` archive locally. Bodies are free-form in the
daemon's OpenAPI, so list/trigger return dicts; the archive download
returns raw bytes.
"""

from __future__ import annotations

from typing import Any

from openccu_loom_client.operations._base import _OperationsBase, path_segment
from openccu_loom_client.wire.rest import BackupEntry, BackupRun, BackupStorageInfo


class BackupOperations(_OperationsBase):
    """Trigger / list / download / restore CCU backups (admin)."""

    async def trigger_backup(self) -> dict[str, Any]:
        """Trigger a CCU backup. Wire: ``POST /backups``."""
        payload = await self._transport.request(method="POST", path="/backups", allow_retry=False)
        return dict(payload or {})

    async def get_backup_run(self, *, backup_id: str) -> BackupRun:
        """
        Report how the backup :meth:`trigger_backup` named is going, or went.

        Wire: ``GET /backups/{id}`` (admin, daemon api ≥ 21.31.0). ``state`` is
        ``running``, ``succeeded`` — ``backup`` is then the stored archive — or
        ``failed``, with ``error``. An older daemon answers 404 or 405. A
        daemon that serves the route answers 404 for a backup it does not
        know: never started, deleted, or lost with a restart while it ran.
        """
        payload = await self._transport.request(method="GET", path=f"/backups/{path_segment(backup_id)}")
        return BackupRun.model_validate(payload or {})

    async def list_backups(self) -> list[BackupEntry]:
        """List locally stored backups (``GET /backups`` returns a JSON array of ``BackupEntry``)."""
        payload = await self._transport.request(method="GET", path="/backups")
        return [BackupEntry.model_validate(item) for item in (payload or [])]

    async def get_storage_info(self) -> BackupStorageInfo:
        """
        Report where the archives live, how many there are and their size.

        Wire: ``GET /backups/storage`` (admin, daemon api ≥ 7.3.0). The
        directory is not derivable by a client: ``backup.dir`` is empty in
        the common case, and a CCU add-on install resolves it per start
        from the CCU's own backup target.

        ``available=False`` means the daemon could not create its archive
        directory at all (read-only mount, missing permissions) — an empty
        :meth:`list_backups` then says nothing about the CCU.
        """
        payload = await self._transport.request(method="GET", path="/backups/storage")
        return BackupStorageInfo.model_validate(payload or {})

    async def download_backup(self, *, backup_id: str) -> bytes:
        """Stream a backup ``.sbk`` file. Wire: ``GET /backups/{id}/download``."""
        return await self._transport.request_bytes(method="GET", path=f"/backups/{path_segment(backup_id)}/download")

    async def upload_backup(
        self,
        *,
        content: bytes,
        filename: str = "backup.sbk",
        total_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """
        Import an externally produced ``.sbk`` archive (admin).

        Wire: ``POST /backups/upload`` (multipart, 201). The stored
        archive then restores through :meth:`restore_backup` like any
        locally-taken backup.

        The daemon inspects the archive before storing it, so picking the
        wrong file fails here rather than at restore time when the CCU is
        already being wiped. The check is structural — a readable tar
        carrying ``usr_local.tar.gz`` and its signature; the signature
        itself cannot be verified without the CCU's key material and is
        not claimed to be. Returns the :class:`BackupEntry` fields plus
        ``firmware_version`` / ``product`` read from the archive, so the
        caller can compare them against the target CCU.

        Raises the usual typed errors: 409 (:class:`LoomConflictError`) while
        ten or more uploaded archives are stored (daemon api ≥ 21.27.0; none
        is removed by itself, so delete some first), 413 when the archive
        exceeds the accepted size, 422 when it is not a CCU system backup (unreadable
        as a tar, or missing the configuration archive or its signature),
        503 when the daemon has no upload storage wired up. Requires
        daemon api ≥ 3.10.0.

        ``total_timeout_seconds`` caps the whole transfer; by default a
        large archive on a slow link is bounded only by the per-chunk
        stall timeout.
        """
        payload = await self._transport.request_upload(
            method="POST",
            path="/backups/upload",
            field_name="file",
            filename=filename,
            content=content,
            total_timeout_seconds=total_timeout_seconds,
        )
        return dict(payload or {})

    async def delete_backup(self, *, backup_id: str) -> None:
        """
        Delete one stored archive (admin, daemon api ≥ 7.3.0).

        Wire: ``DELETE /backups/{id}`` (204). Unrecoverable — the archive
        may be the only copy of that CCU's configuration the daemon holds,
        so a caller confirms against the named archive rather than "this
        backup". Deleting one that is not there succeeds: the caller asked
        for it to be gone, and it is. Retried like the other idempotent
        verbs for exactly that reason.
        """
        await self._transport.request(method="DELETE", path=f"/backups/{path_segment(backup_id)}")

    async def restore_backup(self, *, backup_id: str) -> None:
        """
        Restore a CCU backup from a stored snapshot.

        Wire: ``POST /backups/{id}/restore``. Not retried — a restore is
        a destructive, non-idempotent CCU operation.
        """
        await self._transport.request(
            method="POST", path=f"/backups/{path_segment(backup_id)}/restore", allow_retry=False
        )
