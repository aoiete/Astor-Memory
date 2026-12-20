# Phase E MCP server.py 补丁 (2026-09-16)

EvoX Desktop 把它的 MCP server 存放在
`C:\Users\<user>\.evox\agent\mcp-servers\astor-memory-rest-mcp\server.py`。
那个 workspace **不是 git 仓库**，所以 Phase E 的改动需要带外发布。
本补丁精确记录了往那个文件里加了什么。用 `git apply` 应用，
或在下文标记的位置手工改。

## 1. 在最顶部（docstring 之后）加 8 行

紧跟模块 docstring 的收尾 `"""` 之后、**任何**其他代码之前，加：

```python
from __future__ import annotations

import json
import os
import sys
import uuid
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# Phase E (2026-09-16): when ASTOR_MEMORY_SRC is set, import the
# monkey-patching extension that adds ``astor_auto_observe`` and exposes
# the source repo to the gateway. This keeps the high-sensitivity
# server.py untouched in spirit while allowing new tools without a
# full server.py rewrite.
import os as _os_e
_sys_path_e = _os_e.environ.get("ASTOR_MEMORY_SRC")
if _sys_path_e:
    import sys as _sys_e
    # The extension file lives at <ASTOR_MEMORY_SRC>/astor_memory/mcp_server_extension.py
    # so we need both the source root AND its astor_memory subpackage on sys.path.
    for _p in (_sys_path_e, os.path.join(_sys_path_e, "astor_memory")):
        if _p and _p not in _sys_e.path:
            _sys_e.path.insert(0, _p)
    try:
        import mcp_server_extension as _mcp_ext_e  # noqa: F401
        # Phase E: explicitly pass the MCP gateway module so the extension
        # doesn't accidentally patch ``astor_memory.server``.
        # When the script is invoked as ``python server.py``, ``__main__``
        # is the server module itself. When invoked via ``python -c`` or
        # ``import server``, ``__main__`` is the test driver and lacks
        # ``list_tools``. Probe both names; prefer whichever has the gateway
        # function.
        _gw = None
        for _name in ("__main__", "server"):
            _mod = sys.modules.get(_name)
            if _mod is not None and hasattr(_mod, "list_tools") and hasattr(_mod, "call_tool"):
                _gw = _mod
                break
        _mcp_ext_e.install(_gw)
    except Exception as _e_exc:
        # If the extension can't be imported (e.g. ASTOR_MEMORY_SRC
        # not on disk), the gateway silently falls back to its
        # built-in tools only.
        sys.stderr.write(f"[mcp_server] extension load failed: {_e_exc}\n")
del _os_e, _sys_path_e
try:
    del _mcp_ext_e
except NameError:
    pass
```

**重要**：这块必须在 docstring `"""` **之后**、任何 `from __future__`
import **之前**。直接放在 docstring 下面。

## 2. 用延迟 install 调用包住 `list_tools()` 的函数体

找到 server.py 约第 270 行的 `def list_tools() -> dict[str, Any]:`。
把函数体的第一行（当前为空或 docstring）替换为：

```python
def list_tools() -> dict[str, Any]:
    # Phase E (2026-09-16): re-attempt install now that list_tools is defined.
    try:
        import mcp_server_extension as _mcp_ext_e_rt  # noqa: F401
        _gw = None
        for _name in ("__main__", "server"):
            _mod = sys.modules.get(_name)
            if _mod is not None and hasattr(_mod, "list_tools") and hasattr(_mod, "call_tool"):
                _gw = _mod
                break
        _mcp_ext_e_rt.install(_gw)
    except Exception:
        pass
    return {
        "tools": [
```

这保证补丁在第一次 `tools/list` 调用时被应用，
从而让上面的 import 块即使在 `list_tools` 定义之前就被 import
也能成功。

## 3. 验证

启动 MCP server 之前设置环境变量：

```bash
export ASTOR_DIR='<runtime-dir>'
export ASTOR_MEMORY_SRC='D:\ai\astor-memory'

# Per-agent identity — each agent framework sets its own:
#   EvoX  desktop  → ASTOR_MEMORY_AGENT_ID=evox
#   Claude        → ASTOR_MEMORY_AGENT_ID=claude
#   Cursor        → ASTOR_MEMORY_AGENT_ID=cursor
#   (default if unset → astor_memory_mcp)
export ASTOR_MEMORY_AGENT_ID=evox

# Per-user identity (optional override, default = admin):
# export ASTOR_MEMORY_USER_ID=<repo-owner>

python server.py
```

然后：

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | python server.py
```

第二次 `tools/list` 调用必须显示 **9 个工具**，其中包含
`astor_auto_observe`。如果只有 8 个，说明延迟补丁 install
没有触发 —— 检查 import 顺序。

验证 Astor 看到了每 agent 的身份：

```bash
sqlite3 $ASTOR_DIR/public/memory/astor_bus_public.db \
  "SELECT agent_id, source, count(*) FROM events
   WHERE source LIKE '%auto_observe%' OR source = 'hermes.astor_auto_observe'
   GROUP BY agent_id, source"
```

预期在 EvoX + Hermes 各自跑过 auto-observe hook 之后：
出现不同的 `agent_id="evox"` 和 `agent_id="astor_memory_adapter"`
（Hermes adapter 的 agent_id，与 EvoX 的不同）。

## 引用的文件

- `astor_memory/mcp_server_extension.py` —— 真正做 monkey-patch 的
  模块（commit `3eeab4b`）。
- `astor_memory/mcp_auto_observe.py` —— 纯逻辑 tool handler。
  **`/v1/write` 的 body 必须包含 `transport: "direct"`，否则 Astor 的
  `_resolve_agent_context` 会回退到 `agent_id='rest_api'`**
  （已在 commit `dcb895e` 修复）。
- `astor_memory/forge/extractor.py` —— 提供
  `astor_auto_observe(text, agent_id, user_id, namespace)`。
- `docs/auto-memory.md` —— 完整 Phase E 规范与集成指南。
