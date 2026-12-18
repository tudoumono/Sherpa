"""起動時の処理（env の初回の投入・起動時の検査・掃除・補完のスレッド）の部品。`sherpa.lifespan` と健康確認（`sherpa.routers.system`）が置き場所のモジュールの名前で呼ぶ。
部品の外へ出す名前は `seed_openai_endpoint_from_env`（OpenAI の接続先の初回の投入と確定の印・回答のワーカーの起動が呼ぶ）と、`__all__` に書いた下位モジュール。
旧の入口 `sherpa.api` も同じ名前を置き場所へ回す。
守ること: 下位モジュールはここで import しない。
"""
from __future__ import annotations

from .env_seed import _seed_openai_endpoint_from_env as seed_openai_endpoint_from_env  # noqa: F401

__all__ = ["auth_boot", "checks", "env_seed", "env_seed_prefs", "maintenance", "seed_openai_endpoint_from_env"]
