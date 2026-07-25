from dataclasses import dataclass

from rag_agent.prompts import DEFAULT_TEMPLATE, resolve_prompt


@dataclass
class _FakePromptVersion:
    """mlflow.entities.model_registry.PromptVersion の最小限のフェイク。
    resolve_prompt() は .template / .version 属性しか参照しないため、これで十分。
    """

    template: str
    version: int


def test_resolve_prompt_uses_registry_template_and_version_when_found():
    fake = _FakePromptVersion(template="カスタムプロンプト", version=7)

    template, version = resolve_prompt(fake)

    assert template == "カスタムプロンプト"
    assert version == "7"


def test_resolve_prompt_falls_back_to_default_when_none():
    # None は「未登録」「productionエイリアス未設定」「読み込み時に例外が発生した」の
    # いずれの場合でも呼び出し側（agent.pyの_load_system_prompt）が渡すフォールバック
    # シグナル。ログ出力・例外処理は呼び出し側の責務のため、ここでは純粋なマッピングだけ検証する。
    template, version = resolve_prompt(None)

    assert template == DEFAULT_TEMPLATE
    assert version == "default"


def test_resolve_prompt_version_is_always_a_string():
    fake = _FakePromptVersion(template="x", version=12)

    _template, version = resolve_prompt(fake)

    assert isinstance(version, str)
