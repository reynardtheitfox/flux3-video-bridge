from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.image_workflow import parse_image_workflow
from app.workflow import WorkflowError


def test_image_workflow_derives_landscape_portrait_and_square() -> None:
    expected = [
        (1536, 1024, "landscape"),
        (1024, 1536, "portrait"),
        (1024, 1024, "square"),
    ]

    for width, height, aspect_ratio in expected:
        request = parse_image_workflow(
            {
                "image": {
                    "class_type": "HermesImageGenerate",
                    "inputs": {
                        "prompt": "A bounded prompt",
                        "width": width,
                        "height": height,
                    },
                }
            }
        )
        assert request.aspect_ratio == aspect_ratio


def test_checked_in_marinara_template_accepts_literal_substitution_result() -> None:
    rendered = (
        Path("marinara-image-workflow.json")
        .read_text()
        .replace("%prompt%", "A bounded prompt")
        .replace("%width%", "1536")
        .replace("%height%", "1024")
    )

    request = parse_image_workflow(json.loads(rendered))

    assert request.prompt == "A bounded prompt"
    assert request.aspect_ratio == "landscape"


@pytest.mark.parametrize("width", ["1024.0", "+1024", "1e3", "１２８", True])
def test_image_workflow_rejects_non_decimal_integer_dimension_strings(width) -> None:
    with pytest.raises(WorkflowError, match="numeric width"):
        parse_image_workflow(
            {
                "image": {
                    "class_type": "HermesImageGenerate",
                    "inputs": {
                        "prompt": "A bounded prompt",
                        "width": width,
                        "height": "1024",
                    },
                }
            }
        )


def test_image_workflow_rejects_additional_nodes() -> None:
    with pytest.raises(WorkflowError, match="exactly one node"):
        parse_image_workflow(
            {
                "image": {
                    "class_type": "HermesImageGenerate",
                    "inputs": {"prompt": "safe", "aspect_ratio": "square"},
                },
                "arbitrary": {"class_type": "SaveImage", "inputs": {}},
            }
        )


def test_image_workflow_rejects_unrecognized_inputs() -> None:
    with pytest.raises(WorkflowError, match="unsupported inputs"):
        parse_image_workflow(
            {
                "image": {
                    "class_type": "HermesImageGenerate",
                    "inputs": {
                        "prompt": "safe",
                        "aspect_ratio": "square",
                        "remote_url": "https://example.invalid/image.png",
                    },
                }
            }
        )
