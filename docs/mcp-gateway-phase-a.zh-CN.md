# MCP Gateway Phase A：local-direct profile

仅 Phase A。

## 身份契约

```text
agent_id   = astor_memory_mcp
transport  = direct
source     = astor_memory_mcp
user_id    = admin      (overridable via ASTOR_MEMORY_USER_ID)
platform*  = None       (must not be set on local-direct)
```

MCP 包是框架无关的（``astor-memory-rest-mcp`` v0.6.0+）。
``agent_id`` **不**绑定到 EvoX 或 Hermes 之类的具体框架；
它标识的是 Astor memory adapter 本身。

## Phase A 新增什么

1. ``astor_memory.agent_identity.AstorRequestContext`` dataclass
2. ``parse_local_direct_profile(profile: dict | None = None) -> AstorRequestContext``
3. ``context_to_request_body(ctx: AstorRequestContext) -> dict``

这些是 MCP gateway 使用的*wire 层* helper。``parse_local_direct_profile``
拒绝任何 ``platform`` / ``platform_id`` / ``chat_id`` 字段，因为
local-direct agent **不得**声称自己是 bot transport。ACL 仍通过
``user_id`` 解析；``agent_id`` 描述的是生产者。

## Phase A **不**新增什么

- bot resolver（Phase B）
- peer-public 共享（Phase C）
- write/forget 工具

## Phase A 之后的 MCP gateway 工具

| name              | schema change          | behaviour change       |
|-------------------|------------------------|------------------------|
| ``astor_health``  | none                   | unchanged              |
| ``astor_read``    | none                   | + identity-conflict guard |
| ``astor_recall``  | none                   | + identity-conflict guard |
| ``astor_context`` | new, ``inputSchema {}``| returns trusted profile |
| ``astor_capabilities`` | new, ``inputSchema {}`` | returns capability flags |

## 冲突规则

工具参数不得覆盖可信 profile 字段：

```text
agent_id | transport | source | user_id | namespace
```

当某个工具参数命中这些 key 之一、且其值与 profile 不一致时，
gateway 抛 ``ASTOR_IDENTITY_CONFLICT: <key>='...' does not match trusted <key>='...'``。

## 验证

- ``python -m pytest -q tests/test_agent_identity_phase_a.py`` 应通过 7 个测试。
- ``python -m pytest -q tests/test_agent_identity.py tests/test_bot_binding.py tests/test_platform_bridge.py`` 应保持 ≥ 28 个测试。
