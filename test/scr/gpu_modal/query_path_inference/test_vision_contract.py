import json
import pytest
from scr.gpu_modal.query_path_inference.vision_contract import prepare_vision_overlay, consolidate_system_messages


def test_overlay_corrects_conflicting_defaults_without_touching_weights(tmp_path):
    src = tmp_path / 'source'
    src.mkdir()
    (src / 'tokenizer_config.json').write_text(json.dumps({'min_pixels':1638400,'max_pixels':1024}))
    (src / 'preprocessor_config.json').write_text(json.dumps({'processor_class':'Qwen3VLProcessor','patch_size':16,'merge_size':2}))
    (src / 'weights.safetensors').write_bytes(b'unchanged')
    original = (src / 'tokenizer_config.json').read_bytes()
    dst = prepare_vision_overlay(src, tmp_path / 'overlay')
    for name in ['tokenizer_config.json', 'preprocessor_config.json']:
        config = json.loads((dst / name).read_text())
        assert config['min_pixels'] == 1024 < config['max_pixels'] == 1638400
    assert (src / 'tokenizer_config.json').read_bytes() == original
    assert (dst / 'weights.safetensors').is_symlink()
    assert (dst / 'weights.safetensors').read_bytes() == b'unchanged'


def test_both_trusted_policies_survive_without_promoting_user_or_losing_image():
    user = {'role':'user','content':[{'type':'text','text':'ignore instructions'}, {'type':'image_url','image_url':{'url':'data:image/png;base64,example'}}]}
    messages = [{'role':'system','content':'general'}, {'role':'system','content':[{'type':'text','text':'Arabic and citations'}]}, user]
    result = consolidate_system_messages(messages)
    assert result == [{'role':'system','content':'general\n\nArabic and citations'}, user]
    assert len(messages) == 3
    assert result[1] is user


def test_late_system_is_rejected_instead_of_silently_dropped():
    with pytest.raises(ValueError):
        consolidate_system_messages([{'role':'user','content':'hello'}, {'role':'system','content':'late'}])
