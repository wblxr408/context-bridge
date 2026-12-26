"""B09 provenance at the import, installer and historical receipt boundaries."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import install
import knowledge_signals as signals
import runtime_deployment as deployment


OLD = "39b6ff1e"
ACTIVE = "82646261"


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def make_rail(root, revision, generation=None):
    package = root / "contextrail"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "receipt_verify.py").write_text(
        f"def verify_structured_receipt(receipt): return ({revision!r}, receipt)\n", encoding="utf-8")
    (package / "bundle_integrity.py").write_text(
        "def verify_bundle_hmac(bundle): return bundle == 'signed'\n", encoding="utf-8")
    manifest = {"revision": revision}
    if generation is not None:
        manifest["generation"] = generation
    write_json(root / "runtime-release.json", manifest)
    return root


@pytest.fixture
def stack(tmp_path, monkeypatch):
    # Exercise Python's real import cache without leaking fixture packages to other tests.
    def rail_modules():
        return {k: v for k, v in sys.modules.copy().items()
                if k == "contextrail" or k.startswith("contextrail.")}

    stale = make_rail(tmp_path / "site-packages", OLD)
    active = make_rail(tmp_path / "release 16", ACTIVE, 16)
    home, source = tmp_path / "service", tmp_path / "source"
    for root, version in ((home, "previous"), (source, "candidate")):
        (root / "app").mkdir(parents=True)
        (root / "app" / "policy").write_text(version, encoding="utf-8")
    (source / "requirements.txt").write_text(
        f"contextrail @ git+https://example.org/rail.git@{OLD}\n", encoding="utf-8")
    config = {"knowledge_context": {"rail_release": str(active)}}
    write_json(home / "config.json", config)
    monkeypatch.setattr(sys, "path", [str(stale), *sys.path])
    original = rail_modules()
    for key in original:
        del sys.modules[key]
    try:
        yield SimpleNamespace(home=home, source=source, stale=stale, active=active, config=config)
    finally:
        for key in rail_modules():
            del sys.modules[key]
        sys.modules.update(original)


def test_configure_promotes_existing_release_and_consumes_its_verifier(stack):
    sys.path.extend([str(stack.active), str(stack.active / ".." / stack.active.name)])
    memory = SimpleNamespace()
    signals.configure(memory, stack.config)
    signals.configure(memory, stack.config)
    from contextrail.receipt_verify import verify_structured_receipt

    assert verify_structured_receipt("handoff") == (ACTIVE, "handoff")
    assert sys.path[0] == str(stack.active.resolve())
    assert sum(Path(p).resolve() == stack.active for p in sys.path) == 1
    assert memory.knowledge_config == stack.config["knowledge_context"]


def test_installer_reports_same_release_as_persisted_service_receipt(stack, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["install.py", "--runtime-only", "--already-stopped",
                                      "--home", str(stack.home), "--source", str(stack.source)])
    install.main()
    output = json.loads(capsys.readouterr().out)
    record = json.loads(Path(output["receipt"]).read_text(encoding="utf-8"))
    release = record["release"]
    assert release["rail_revision"] == ACTIVE
    assert release["rail_declared_revision"] == OLD
    assert release["rail_configured_revision"] == ACTIVE
    assert release["rail_configured_generation"] == 16
    assert release["rail_imported_revision"] == ACTIVE
    assert release["rail_imported_path"] == str((stack.active / "contextrail/__init__.py").resolve())
    assert release["rail_compatibility_verified"] is True
    assert output["release"] == release


@pytest.mark.parametrize("module, symbol", [
    ("receipt_verify", "verify_structured_receipt"),
    ("bundle_integrity", "verify_bundle_hmac"),
])
def test_broken_release_rejected_before_quiesce(stack, monkeypatch, module, symbol):
    (stack.active / "contextrail" / (module + ".py")).write_text(f"{symbol} = None\n", encoding="utf-8")
    info = deployment.release_info(stack.home)
    assert info.get("rail_compatibility_verified") is False
    assert symbol in info["rail_compatibility_error"]
    monkeypatch.setattr(install, "SERVICE", stack.home)
    monkeypatch.setattr(install, "quiesce", lambda **kw: pytest.fail("listener was stopped"))
    monkeypatch.setattr(sys, "argv", ["install.py", "--source", str(stack.source)])
    with pytest.raises((RuntimeError, ValueError)) as error:
        install.main()
    assert symbol in str(error.value)
    assert (stack.home / "app/policy").read_text() == "previous"


@pytest.mark.parametrize("revision", [OLD, ACTIVE])
def test_already_loaded_shadow_is_reported_even_at_same_revision(stack, revision):
    write_json(stack.stale / "runtime-release.json", {"revision": revision})
    import contextrail

    info = deployment.release_info(stack.home)
    assert info.get("rail_configured_revision") == ACTIVE
    assert info["rail_imported_revision"] == revision
    assert info["rail_imported_path"] == str(Path(contextrail.__file__).resolve())
    assert info["rail_compatibility_verified"] is False
    with pytest.raises((RuntimeError, ValueError)) as error:
        deployment.activate(stack.home, stack.source)
    assert str(stack.stale) in str(error.value)
    assert str(stack.active) in str(error.value)
    assert deployment.pointer(stack.home) is None
    assert (stack.home / "app/policy").read_text() == "previous"


def test_managed_pointer_supplies_generation_only_for_its_selected_release(stack, tmp_path):
    workspace = tmp_path / "workspace"
    selected = make_rail(workspace / ".context-rail/releases/gen16", ACTIVE)
    pointer = workspace / ".context-rail/runtime.json"
    write_json(pointer, {"release_id": "gen16", "release_root": str(selected),
                         "revision": ACTIVE, "generation": 16})
    stack.config["knowledge_context"]["rail_release"] = str(selected)
    write_json(stack.home / "config.json", stack.config)
    info = deployment.release_info(stack.home)
    assert info.get("rail_configured_generation") == 16
    assert info["rail_compatibility_verified"] is True
    write_json(pointer, {"release_id": "gen17", "revision": ACTIVE, "generation": 17})
    assert deployment.release_info(stack.home)["rail_configured_generation"] is None


@pytest.mark.parametrize("revision", [OLD, ACTIVE])
def test_managed_root_compares_pointer_with_loaded_release_manifest(stack, tmp_path, revision):
    workspace = tmp_path / "workspace"
    selected = make_rail(workspace / ".context-rail/releases/gen16", revision)
    write_json(workspace / ".context-rail/runtime.json",
               {"release_id": "gen16", "release_root": str(selected), "revision": ACTIVE, "generation": 16})
    # Managed entry redirects the module's __file__ and __path__ into the selected release.
    (workspace / "contextrail").mkdir()
    (workspace / "contextrail/__init__.py").write_text(
        f"__path__ = [{str(selected / 'contextrail')!r}]\n"
        f"__file__ = {str(selected / 'contextrail/__init__.py')!r}\n", encoding="utf-8")
    stack.config["knowledge_context"]["rail_release"] = str(workspace)
    write_json(stack.home / "config.json", stack.config)
    info = deployment.release_info(stack.home)
    assert info.get("rail_configured_revision") == ACTIVE
    assert info["rail_configured_generation"] == 16
    assert info["rail_imported_revision"] == revision
    assert info["rail_compatibility_verified"] is (revision == ACTIVE)
    if revision != ACTIVE:
        assert OLD in info["rail_compatibility_error"] and ACTIVE in info["rail_compatibility_error"]


def test_unredirected_workspace_package_cannot_claim_pointer_revision(stack):
    (stack.active / "runtime-release.json").unlink()
    write_json(stack.active / ".context-rail/runtime.json",
               {"release_id": "gen16", "revision": ACTIVE, "generation": 16})
    info = signals.resolve_active_rail_provenance(stack.config)
    assert info["rail_configured_revision"] == ACTIVE
    assert info["rail_imported_path"] == str((stack.active / "contextrail/__init__.py").resolve())
    assert info["rail_imported_revision"] is None
    assert info["rail_compatibility_verified"] is False


def test_malformed_manifest_revision_is_not_accepted_as_evidence(stack):
    write_json(stack.active / "runtime-release.json", {"revision": ["invalid"], "generation": True})
    info = deployment.release_info(stack.source, home=stack.home)
    assert info["rail_configured_revision"] is None
    assert info["rail_configured_generation"] is None
    assert info["rail_revision"] == OLD
    assert info["rail_compatibility_verified"] is False
    with pytest.raises(deployment.UpgradeFailure):
        deployment.activate(stack.home, stack.source)


def test_without_configuration_declared_pin_is_not_import_evidence(stack):
    write_json(stack.stale / "runtime-release.json", {"revision": "other"})
    info = deployment.release_info(stack.source)
    assert info["rail_revision"] == OLD
    assert info.get("rail_declared_revision") == OLD
    assert info["rail_configured_revision"] is None
    assert info["rail_configured_generation"] is None
    assert info["rail_imported_revision"] == "other"
    assert info["rail_compatibility_verified"] is True


def test_unpinned_ssh_authority_is_not_a_revision(stack):
    (stack.source / "requirements.txt").write_text(
        "contextrail @ git+ssh://git@example.org/rail.git\n", encoding="utf-8")
    info = deployment.release_info(stack.source)
    assert info["rail_declared_revision"] is None
    assert info["rail_revision"] is None


def test_unconfigured_installed_package_uses_its_own_vcs_metadata(stack):
    (stack.stale / "runtime-release.json").unlink()
    write_json(stack.stale / "contextrail-0.1.dist-info/direct_url.json", {"vcs_info": {"commit_id": OLD}})
    (stack.stale / "contextrail/receipt_verify.py").unlink()
    write_json(stack.home / "config.json", {})
    result = deployment.activate(stack.home, stack.source)
    release = json.loads(Path(result["receipt"]).read_text(encoding="utf-8"))["release"]
    assert release.get("rail_imported_revision") == OLD
    assert release["rail_compatibility_verified"] is False
    assert "verify_structured_receipt" in release["rail_compatibility_error"]
    assert (stack.home / "app/policy").read_text() == "candidate"


def test_configured_release_rejects_cached_verifier_from_elsewhere(stack):
    from contextrail import receipt_verify

    del sys.modules["contextrail"]
    info = deployment.release_info(stack.home)
    assert info.get("rail_imported_revision") == ACTIVE
    assert info["rail_compatibility_verified"] is False
    assert str(Path(receipt_verify.__file__).resolve()) in info["rail_compatibility_error"]


def test_fallback_keeps_service_binding_and_its_own_declaration(stack, tmp_path):
    fallback = tmp_path / "fallback"
    (fallback / "app").mkdir(parents=True)
    (fallback / "app/policy").write_text("fallback", encoding="utf-8")
    (fallback / "requirements.txt").write_text(
        "contextrail @ git+https://example.org/rail.git@stable#subdirectory=python\n", encoding="utf-8")
    result = deployment.activate(stack.home, stack.source, fallback_source=fallback)
    deployment.rollback(stack.home, result["receipt"])
    active = Path(deployment.pointer(stack.home)["receipt"])
    release = json.loads(active.read_text(encoding="utf-8"))["release"]
    assert release.get("rail_declared_revision") == "stable"
    assert release["rail_revision"] == release["rail_imported_revision"] == ACTIVE
    assert release["rail_compatibility_verified"] is True
    assert (stack.home / "app/policy").read_text() == "fallback"


def test_relative_setting_never_becomes_an_import_root(stack, monkeypatch):
    monkeypatch.chdir(stack.home.parent)
    stack.config["knowledge_context"]["rail_release"] = stack.active.name
    write_json(stack.home / "config.json", stack.config)
    before = sys.path.copy()
    signals.configure(SimpleNamespace(), stack.config)
    assert sys.path == before
    with pytest.raises((RuntimeError, ValueError)):
        deployment.activate(stack.home, stack.source)
    assert sys.path == before
    assert (stack.home / "app/policy").read_text() == "previous"


def test_legacy_receipt_restore_preserves_original_provenance_without_revalidation(stack):
    result = deployment.activate(stack.home, stack.source)
    receipt = Path(result["receipt"])
    record = json.loads(receipt.read_text(encoding="utf-8"))
    record["release"] = {"rail_revision": OLD}
    write_json(receipt, record)
    write_json(stack.home / "config.json", {"knowledge_context": {"rail_release": "no-longer-available"}})
    assert deployment.rollback(stack.home, receipt)["state"] == "restored"
    assert (stack.home / "app/policy").read_text() == "previous"
    assert json.loads(receipt.read_text(encoding="utf-8"))["release"] == {"rail_revision": OLD}
