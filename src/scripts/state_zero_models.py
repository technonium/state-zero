"""Application media identities; installed gflow keeps independently checked literals."""

import os

FLOW_IMAGE_ALIAS = os.getenv('FLOW_IMAGE_MODEL', 'nano2')
try:
    FLOW_IMAGE_LABEL, FLOW_IMAGE_ENUM, FLOW_IMAGE_WIRE, FLOW_IMAGE_LISTING_CODE = {
        'nano2': ('Nano Banana 2.1', 'NARWHAL', 'BELUGA', 36),
        'nano3': ('Nano Banana 3', 'BELUGA_THINKING_MED', 'BELUGA_THINKING_MED', 38),
    }[FLOW_IMAGE_ALIAS]
except KeyError:
    raise ValueError('FLOW_IMAGE_MODEL must be nano2 or nano3') from None
FLOW_VIDEO_LABEL = 'Omni 1.2 Flash'
FLOW_VIDEO_ALIAS = 'omni-1.2-flash'
FLOW_VIDEO_RESULT = 'omni_1_2_flash'
FLOW_VIDEO_ENUM = 'OMNI_1_2_FLASH'
GOOGLE_IMAGE_MODEL = 'gemini-nano-banana-2.1'
GOOGLE_VIDEO_MODEL = 'gemini-omni-1.2-flash'
GEMINI_MODEL = 'gemini-4-hydrogen'
# Text model for every prompt stage, via OpenRouter (was minimax/minimax-m2.5 until 16 Nov 2026).
PROMPT_MODEL = 'anthropic/claude-haiku-5.5'


def flow_video_model_matches(model: object) -> bool:
    # The patch owns this pure wire predicate; the CLI never imports app constants.
    from gflow_cli.api.video import is_omni12_i2v_model
    return is_omni12_i2v_model(model)
