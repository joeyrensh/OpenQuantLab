"""Load and render reusable custom-prompt presets for the AI analysis panel."""

from dash import html
from ruamel.yaml import YAML

from finance import FINANCE_ROOT


PROMPT_PRESETS_PATH = FINANCE_ROOT / "conf" / "prompts" / "custom_query_presets.yaml"


def load_common_prompt_presets():
    config = YAML(typ="safe").load(PROMPT_PRESETS_PATH.read_text(encoding="utf-8"))
    presets = config.get("presets", []) if isinstance(config, dict) else []
    return [
        preset
        for preset in presets
        if isinstance(preset, dict)
        and preset.get("value")
        and preset.get("label")
        and preset.get("prompt")
    ]


def common_prompt_buttons(scope):
    """Render clickable capsule buttons for the shared prompt preset list."""
    return [
        html.Button(
            preset["label"],
            id={"type": "ai-summary-prompt-preset", "index": preset["value"], "scope": scope},
            n_clicks=0,
            type="button",
            className="ai-summary-prompt-chip",
            title=preset.get("summary") or "Fill the prompt input with this template",
        )
        for preset in load_common_prompt_presets()
    ]


def common_prompt_for_value(value):
    """Resolve a selected preset from config, without embedding prompt text here."""
    for preset in load_common_prompt_presets():
        if preset["value"] == value:
            return preset["prompt"]
    return None


def common_prompt_summary(value):
    """Short text used to fill the editable box, so the panel stays readable.

    Falls back to the full prompt when a preset has no summary, so behaviour never regresses.
    """
    for preset in load_common_prompt_presets():
        if preset["value"] == value:
            return preset.get("summary") or preset["prompt"]
    return None


def common_prompt_expand(text):
    """Expand an untouched preset summary back to its full prompt; leave edited text unchanged.

    The Dash box is filled with a preset's short summary, but the model must still receive the
    full definition. If the box still equals a preset summary (the user did not edit it) we send
    that preset's full prompt; any edit makes it a genuine custom question sent verbatim.
    """
    if not text:
        return text
    wanted = text.strip()
    for preset in load_common_prompt_presets():
        summary = (preset.get("summary") or "").strip()
        if summary and wanted == summary:
            return preset["prompt"]
    return text
