"""The newest access template version the app offers (Settings.access_template_published).

The staging spec sets CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED only after the bucket holds that
version (infra/cloudformation/published/README.md, steps 2 and 3). The code's own default is what
the app offers when the variable is missing, so it must say the same as the spec: lower, and the
app hides an update customers can get; higher, and it offers a template the bucket does not hold.
"""

from __future__ import annotations

from typing import Any

import yaml
from test_cloudformation import TEMPLATES, load

from cloudoptics.connectors import aws
from cloudoptics.platform.settings import Settings

APP_SPEC = TEMPLATES.parents[1] / "infra" / "digitalocean" / "app.yaml"
KEY = "CLOUDOPTICS_ACCESS_TEMPLATE_PUBLISHED"


def _spec_values(node: Any) -> list[str]:
    if isinstance(node, dict):
        found = [str(node["value"])] if node.get("key") == KEY else []
        return found + [v for child in node.values() for v in _spec_values(child)]
    if isinstance(node, list):
        return [v for child in node for v in _spec_values(child)]
    return []


def test_the_default_is_the_version_staging_says_is_published() -> None:
    values = set(_spec_values(yaml.safe_load(APP_SPEC.read_text())))
    assert len(values) == 1, f"{KEY} must have one value in app.yaml, got {sorted(values)}"
    assert Settings.model_fields["access_template_published"].default == values.pop()


def test_the_published_version_is_never_newer_than_the_published_copy() -> None:
    published = load("published/cloudoptics-access.yaml")["Metadata"]["cloudoptics"]
    default = Settings.model_fields["access_template_published"].default
    assert aws.version_tuple(default) <= aws.version_tuple(published["templateVersion"])
    assert aws.version_tuple(published["templateVersion"]) <= aws.version_tuple(
        aws.ACCESS_TEMPLATE_VERSION
    )
