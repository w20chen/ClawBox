from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fcntl")
spec = importlib.util.spec_from_file_location(
    "collector_refresh", Path(__file__).parents[1] / "scripts/refresh-swe-collector-images.py",
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class Missing(Exception):
    pass


class Templates:
    def __init__(self):
        self.items = {
            "old": SimpleNamespace(status="READY", image_info="old-image"),
            "new": SimpleNamespace(status="READY", image_info="new-image"),
        }
        self.deleted = []

    def get(self, key):
        if key not in self.items:
            raise Missing(key)
        return self.items[key]

    def delete(self, key):
        self.deleted.append(key)
        del self.items[key]


def record():
    return dict(status="template-ready", old_template_id="old", new_template_id="new",
                old_image="old-image", new_image="new-image")


def test_retirement_and_resume_keep_replacement():
    api, state = Templates(), record()
    module.retire_replaced_template(state, api, Missing)
    assert api.deleted == ["old"] and "new" in api.items
    assert state["old_template_retired_at"] > 0
    module.retire_replaced_template(state, api, Missing)
    module.retire_replaced_template(record(), api, Missing)
    assert api.deleted == ["old"]


@pytest.mark.parametrize("change", ["same-id", "unfinished", "not-ready", "new-image", "old-image"])
def test_retirement_rejects_unverified_replacement(change):
    api, state = Templates(), record()
    if change == "same-id":
        state["new_template_id"] = "old"
    elif change == "unfinished":
        state["status"] = "template-building"
    elif change == "not-ready":
        api.items["new"].status = "BUILDING"
    elif change == "new-image":
        api.items["new"].image_info = "unexpected-image"
    else:
        api.items["old"].image_info = "unexpected-image"
    with pytest.raises(RuntimeError):
        module.retire_replaced_template(state, api, Missing)
    assert api.deleted == []


def test_api_refusal_does_not_claim_retirement():
    api, state = Templates(), record()

    def refuse(key):
        raise RuntimeError("template is still in use")

    api.delete = refuse
    with pytest.raises(RuntimeError, match="still in use"):
        module.retire_replaced_template(state, api, Missing)
    assert "old_template_retired_at" not in state
    assert "old" in api.items and "new" in api.items


def local_record():
    return dict(
        status="template-ready", new_template_id="new",
        new_image="registry/repository@sha256:abc",
    )


def command(returncode=0, *, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_local_image_removed_only_after_ready_digest_match():
    api, state, removed = Templates(), local_record(), []
    api.items["new"].image_info = state["new_image"]
    inspect = lambda *args, **kwargs: command(stdout=json.dumps([{
        "RepoTags": ["registry/repository:case-revision"],
        "RepoDigests": [state["new_image"]],
    }]))
    remove = lambda argv, **kwargs: removed.append(argv) or command()

    module.remove_local_published_image(
        state, "registry/repository:case-revision", "registry/repository", api,
        image_inspect=inspect, image_remove=remove,
    )

    assert removed == [[
        "docker", "image", "rm", "--no-prune",
        "registry/repository:case-revision",
    ]]
    assert state["local_image_cleanup"] == "removed"
    assert state["local_image_removed_at"] > 0


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("unfinished", "before template readiness"),
        ("foreign-tag", "outside the selected registry"),
        ("foreign-digest", "selected registry digest"),
        ("template-not-ready", "not READY"),
        ("template-digest", "published digest"),
        ("local-digest", "local image digest differs"),
    ],
)
def test_local_image_removal_rejects_unverified_target(change, message):
    api, state, removed = Templates(), local_record(), []
    api.items["new"].image_info = state["new_image"]
    tag, registry = "registry/repository:case-revision", "registry/repository"
    local_digest = state["new_image"]
    if change == "unfinished":
        state["status"] = "image-published"
    elif change == "foreign-tag":
        tag = "other/repository:case-revision"
    elif change == "foreign-digest":
        state["new_image"] = "other/repository@sha256:abc"
    elif change == "template-not-ready":
        api.items["new"].status = "BUILDING"
    elif change == "template-digest":
        api.items["new"].image_info = "registry/repository@sha256:different"
    else:
        local_digest = "registry/repository@sha256:different"
    inspect = lambda *args, **kwargs: command(stdout=json.dumps([{
        "RepoTags": [tag], "RepoDigests": [local_digest],
    }]))
    remove = lambda argv, **kwargs: removed.append(argv) or command()

    with pytest.raises(RuntimeError, match=message):
        module.remove_local_published_image(
            state, tag, registry, api,
            image_inspect=inspect, image_remove=remove,
        )
    assert removed == []


def test_local_image_cleanup_resume_accepts_only_missing_exact_tag():
    api, state = Templates(), local_record()
    api.items["new"].image_info = state["new_image"]
    inspect = lambda *args, **kwargs: command(
        returncode=1, stderr="Error response from daemon: No such image",
    )

    module.remove_local_published_image(
        state, "registry/repository:case-revision", "registry/repository", api,
        image_inspect=inspect,
    )

    assert state["local_image_cleanup"] == "already-absent"


def test_overlay_copies_compiled_protocol_validator_from_collector():
    dockerfile = module.overlay_dockerfile(
        "collector@sha256:abc", "revision",
    )
    assert (
        "COPY --from=collector "
        "/opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs "
        "/opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs"
    ) in dockerfile
    assert (
        "COPY --from=collector "
        "/opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs-0.63.2.dist-info "
        "/opt/clawtune/venv/lib/python3.11/site-packages/jsonschema_rs-0.63.2.dist-info"
    ) in dockerfile
