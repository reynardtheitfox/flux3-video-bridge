from __future__ import annotations

import pytest

from app.workflow import WorkflowError, parse_flux3_workflow


def test_parses_marinara_flux3_video_node() -> None:
    workflow = {
        "1": {
            "class_type": "HermesFlux3Video",
            "inputs": {
                "prompt": "A white fox turns toward the camera",
                "duration_seconds": 8,
                "aspect_ratio": "16:9",
                "resolution": "720p",
                "generate_audio": False,
                "grounding": True,
                "image": "frame.png",
            },
        }
    }

    request = parse_flux3_workflow(workflow)

    assert request.prompt == "A white fox turns toward the camera"
    assert request.duration == 8
    assert request.aspect_ratio == "16:9"
    assert request.resolution == "720p"
    assert request.generate_audio is False
    assert request.grounding is True
    assert request.image_name == "frame.png"
    assert request.mode == "image_to_video"


def test_accepts_marinara_integer_duration_placeholder_string() -> None:
    request = parse_flux3_workflow(
        {
            "1": {
                "class_type": "HermesFlux3Video",
                "inputs": {"prompt": "A fox runs", "duration_seconds": "8"},
            }
        }
    )

    assert request.duration == 8


def test_unresolved_marinara_reference_placeholder_selects_text_to_video() -> None:
    request = parse_flux3_workflow(
        {
            "1": {
                "class_type": "HermesFlux3Video",
                "inputs": {
                    "prompt": "A fox runs",
                    "duration_seconds": "8",
                    "image": "%reference_image_name%",
                },
            }
        }
    )

    assert request.image_name is None
    assert request.mode == "text_to_video"


def test_rejects_workflow_without_bridge_node() -> None:
    with pytest.raises(WorkflowError, match="HermesFlux3Video"):
        parse_flux3_workflow({"1": {"class_type": "KSampler", "inputs": {}}})


def test_rejects_out_of_range_duration() -> None:
    workflow = {
        "1": {
            "class_type": "HermesFlux3Video",
            "inputs": {"prompt": "move", "duration_seconds": 21},
        }
    }

    with pytest.raises(WorkflowError, match="between 5 and 20"):
        parse_flux3_workflow(workflow)
