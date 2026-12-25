"""Seal/verify a context handoff directory. Python standard library only."""
import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

REQUIRED = {"START.md", "STATE.md", "INDEX.md", "requirements.json"}
MANIFEST = "manifest.json"
MANIFEST_SIG = "manifest.hmac.json"


def _load_bundle_integrity():
    try:
        import bundle_integrity
        return bundle_integrity
    except ImportError:
        here = Path(__file__).resolve()
        for parent in here.parents:
            candidate = parent / "app"
            if (candidate / "bundle_integrity.py").is_file():
                if str(candidate) not in sys.path:
                    sys.path.insert(0, str(candidate))
                import bundle_integrity
                return bundle_integrity
        raise


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def inventory(root):
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError("Bundle links are not supported: " + str(path))
        if not path.resolve().is_relative_to(root):
            raise ValueError("Path escapes bundle: " + str(path))
        if path.is_file() and path.name not in (MANIFEST, MANIFEST_SIG):
            name = path.relative_to(root).as_posix()
            result[name] = {"bytes": path.stat().st_size, "sha256": digest(path)}
        elif path.is_file() and path not in (root / MANIFEST, root / MANIFEST_SIG):
            raise ValueError(f"Nested {path.name} is not supported")
    return result


def required_files(files):
    for name in REQUIRED:
        if name not in files or files[name]["bytes"] == 0:
            raise ValueError("Missing or empty required file: " + name)


def _bundle_identity(root):
    ledger = json.loads((root / "requirements.json").read_text(encoding="utf-8"))
    return str(ledger.get("task_id", "")), str(ledger.get("snapshot_id", ""))


def seal(root, *, sign=False, key=None, key_path=None, epoch=0, receipt_path=None):
    target = root / MANIFEST
    if target.exists():
        raise ValueError("Already sealed; prepare a new version directory")
    from requirements import check
    check(root)
    files = inventory(root)
    required_files(files)
    data = {"schema": 1, "created_utc": datetime.now(timezone.utc).isoformat(),
            "files": files,
            "scope": "Bundle bytes only; external references and semantic completeness are not verified"}
    # Exclusive creation preserves an existing seal even if another writer races.
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    result = {"status": "sealed", "manifest_sha256": digest(target), "files": len(files)}
    if sign:
        bi = _load_bundle_integrity()
        sig_target = root / MANIFEST_SIG
        if sig_target.exists():
            raise ValueError("Signature file already exists; prepare a new version directory")
        effective_key = bi.load_or_create_hmac_key(key_path=key_path, key=key)
        task_id, snapshot_id = _bundle_identity(root)
        receipt_bytes = Path(receipt_path).read_bytes() if receipt_path is not None else None
        sig = bi.sign_bundle(
            target.read_bytes(),
            receipt_bytes=receipt_bytes,
            key=effective_key,
            epoch=0 if epoch is None else epoch,
            task_id=task_id,
            snapshot_id=snapshot_id,
        )
        with sig_target.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(sig, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        result.update(hmac_signed=True, hmac_sha256=sig["hmac_sha256"], signature_file=MANIFEST_SIG)
    return result


def verify(root, expected=None, *, verify_hmac=False, key=None, key_path=None, expected_epoch=None, receipt_path=None):
    target = root / MANIFEST
    if target.is_symlink():
        raise ValueError("Manifest must not be a symlink")
    actual_digest = digest(target)
    if expected and actual_digest != expected.lower():
        raise ValueError("Manifest hash differs from the source handoff")
    data = json.loads(target.read_text(encoding="utf-8"))
    if data.get("schema") != 1 or not isinstance(data.get("files"), dict):
        raise ValueError("Unsupported manifest")
    for name in data["files"]:
        p = PurePosixPath(name)
        if not name or "\\" in name or ":" in name or p.is_absolute() or ".." in p.parts:
            raise ValueError("Invalid manifest path")
    required_files(data["files"])
    current = inventory(root)
    expected_files = data["files"]
    changes = {
        "missing": sorted(set(expected_files) - set(current)),
        "added": sorted(set(current) - set(expected_files)),
        "changed": sorted(k for k in set(current) & set(expected_files)
                          if current[k] != expected_files[k]),
    }
    if any(changes.values()):
        raise ValueError("Bundle mismatch: " + json.dumps(changes, ensure_ascii=False))
    result = {"status": "verified", "manifest_sha256": actual_digest,
              "source_hash_matched": bool(expected), "files": len(current),
              "semantic_completeness": "not_verified"}
    if verify_hmac:
        bi = _load_bundle_integrity()
        sig_target = root / MANIFEST_SIG
        if sig_target.is_symlink() or not sig_target.is_file():
            raise ValueError("Missing or invalid HMAC signature file: " + MANIFEST_SIG)
        signature = json.loads(sig_target.read_text(encoding="utf-8"))
        effective_key = bi.load_or_create_hmac_key(key_path=key_path, key=key)
        task_id, snapshot_id = _bundle_identity(root)
        receipt_bytes = Path(receipt_path).read_bytes() if receipt_path is not None else None
        bi.verify_bundle(
            target.read_bytes(),
            signature,
            receipt_bytes=receipt_bytes,
            key=effective_key,
            expected_epoch=expected_epoch,
            expected_task_id=task_id,
            expected_snapshot_id=snapshot_id,
        )
        result.update(hmac_verified=True, hmac_sha256=signature["hmac_sha256"])
    return result


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["seal", "verify"])
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--expected-manifest")
    parser.add_argument("--sign", action="store_true", help="Opt-in S7 HMAC-SHA256 signing on seal")
    parser.add_argument("--verify-hmac", action="store_true", help="Opt-in S7 HMAC-SHA256 verification on verify")
    parser.add_argument("--key-file", type=Path, help="Local DPAPI/0600 HMAC key file path")
    parser.add_argument("--epoch", type=int, default=None, help="Epoch integer bound into HMAC signature")
    parser.add_argument("--receipt", type=Path, help="Optional receipt JSON path bound into HMAC signature")
    args = parser.parse_args()
    try:
        root = args.bundle.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("Bundle is not a directory")
        if args.action == "seal" and args.expected_manifest:
            raise ValueError("--expected-manifest is only valid for verify")
        if args.action == "seal" and args.verify_hmac:
            raise ValueError("--verify-hmac is only valid for verify")
        if args.action == "verify" and args.sign:
            raise ValueError("--sign is only valid for seal")
        if args.action == "seal":
            result = seal(
                root,
                sign=args.sign,
                key_path=args.key_file,
                epoch=0 if args.epoch is None else args.epoch,
                receipt_path=args.receipt,
            )
        else:
            result = verify(
                root,
                args.expected_manifest,
                verify_hmac=args.verify_hmac,
                key_path=args.key_file,
                expected_epoch=args.epoch,
                receipt_path=args.receipt,
            )
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
