"""Delivery permissions accepted from authenticated messages and typed user preferences."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from langgraph.store.base import BaseStore, GetOp

_PR = r"(?:创建|新建|提交|发起|建|开|提|发)\s*(?:个|一个)?\s*(?:pr|pull request)(?![a-z0-9_])"
_PR_COMMAND = re.compile(
    r"^(?:请(?:帮我)?|帮我|现在可以|现在|可以|直接|继续)?\s*"
    r"(?:先?(?:审查|评审)(?:后|完)?再|(?:审查|评审)后)?\s*"
    + _PR + r"(?:吧|即可)?$"
)
_PR_CONTINUATION = re.compile(
    r"(?:并(?:且|顺便|顺手)?|然后|[做改修]完|完成后|测试通过后|直接|顺便|顺手)\s*"
    + _PR + r"(?:吧|即可)?(?=\s*(?:[。！!；;，,\n]|$))"
)
_PR_DENIAL = re.compile(r"(?:不(?:要|用)?|别|暂缓|暂不|先不)\s*" + _PR)
_REVIEW_DENIAL = re.compile(r"(?:跳过|不(?:要|用|需要)?|别|免)\s*(?:做|进行)?\s*(?:代码)?\s*(?:审查|评审|review\b)")
_REVIEW_REQUEST = re.compile(r"(?:请|需要|必须|先|进行|安排|保留)\s*(?:做|进行)?\s*(?:代码)?\s*(?:审查|评审|review\b)")
_ACCEPT = re.compile(r"^(?:人工)?(?:验收|验证)(?:已)?(?:通过|没问题|没有问题)(?:\s+([0-9a-f]{7,64}))?$")
_UNCERTAIN = re.compile(r"怎么|如何|要不要|你觉得|能否|能不能|是否|要是|如果|等我|待我|确认后再|假设|例如|比如|还是|吗|[？?]")
_QUOTE = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"]*\"")
_CLAUSE = re.compile(r"[。！!；;，,\n]+|(?:并|然后)\s*(?=" + _PR + ")")
_RULE_COMMAND = re.compile(
    r"^(?:请)?(?:记住[，,：:\s]*)?(?:以后|今后|从现在起)[，,\s]*"
    r"(?P<scope>这个仓库|当前仓库|本仓库|所有仓库)(?:的)?\s*"
    r"(?P<kind>纯文档改动|代码改动|所有改动)?\s*(?:完成后|改完后|后|时)?\s*"
    r"(?:默认|自动)?\s*(?P<action>(?:不)?(?:创建|提)\s*pr|跳过(?:代码)?审查|(?:进行)?(?:代码)?审查)"
    r"[。！!]*$"
)


@dataclass(frozen=True)
class DeliveryRequest:
    create_pr: bool | None = None
    require_review: bool | None = None
    accept: bool = False
    acceptance_sha: str = ""
    candidate_only: bool = False
    after_changes: bool = False


def parse_delivery_request(message: str) -> DeliveryRequest:
    """Interpret explicit delivery commands only from the original user message."""
    text = _QUOTE.sub("", message.strip().casefold()).replace("`", "")
    # A conditional or question may span comma-separated clauses.
    if _UNCERTAIN.search(text) or _RULE_COMMAND.fullmatch(text):
        return DeliveryRequest(create_pr=False if _PR_DENIAL.search(text) else None)
    clauses = [clause.strip() for clause in _CLAUSE.split(text) if clause.strip()]
    acceptance = next((match for part in clauses if (match := _ACCEPT.fullmatch(part))), None)
    direct_pr = any(_PR_COMMAND.fullmatch(part) for part in clauses)
    after_changes = bool(_PR_CONTINUATION.search(text))
    denied = bool(_PR_DENIAL.search(text))
    candidate_only = bool(clauses) and all(
        _ACCEPT.fullmatch(part) or _PR_COMMAND.fullmatch(part)
        or _REVIEW_DENIAL.fullmatch(part) or _REVIEW_REQUEST.fullmatch(part)
        for part in clauses
    )
    return DeliveryRequest(
        create_pr=False if denied else True if direct_pr or after_changes else None,
        require_review=(
            False if _REVIEW_DENIAL.search(text) else True if _REVIEW_REQUEST.search(text) else None
        ),
        accept=acceptance is not None,
        acceptance_sha=(acceptance.group(1) or "") if acceptance is not None else "",
        candidate_only=candidate_only,
        after_changes=not candidate_only and (after_changes or direct_pr),
    )


@dataclass(frozen=True)
class DeliveryPreference:
    action: str
    repository: str
    kind: str
    enabled: bool
    content: str = ""

    @property
    def key(self) -> str:
        scope = "repo_" + hashlib.sha256(self.repository.encode()).hexdigest()[:24] if self.repository else "all"
        return f"workflow.delivery.{self.action}.{scope}.{self.kind}"


def parse_delivery_preference(message: str, repository: str) -> DeliveryPreference | None:
    match = _RULE_COMMAND.fullmatch(message.strip().casefold())
    if match is None:
        return None
    action = match["action"]
    is_pr = action.endswith("pr")
    scope = "" if match["scope"] == "所有仓库" else repository
    kind = {"纯文档改动": "docs", "代码改动": "code"}.get(match["kind"], "any")
    enabled = not action.startswith(("不", "跳过"))
    description = (
        "自动创建 PR" if enabled else "等待明确要求后创建 PR"
    ) if is_pr else (
        "默认审查" if enabled else "默认跳过代码审查"
    )
    return DeliveryPreference(
        "create_pr" if is_pr else "review", scope, kind, enabled,
        f"{scope or '所有仓库'}的{match['kind'] or '所有改动'}完成后，{description}。",
    )


async def save_delivery_preference(store: BaseStore, user_id: int, rule: DeliveryPreference) -> None:
    await store.aput(
        ("preferences", str(user_id)),
        rule.key,
        {
            "content": rule.content,
            "updated_at": datetime.now(UTC).isoformat(),
            "delivery_enabled": rule.enabled,
        },
        index=False,
    )


async def read_delivery_preferences(
    store: BaseStore, user_id: int, repository: str,
) -> tuple[DeliveryPreference, ...]:
    keys = [
        DeliveryPreference(action, scope, kind, False)
        for action in ("create_pr", "review")
        for scope in (repository, "")
        for kind in ("code", "docs", "any")
    ]
    namespace = ("preferences", str(user_id))
    entries = await store.abatch(GetOp(namespace, rule.key) for rule in keys)
    return tuple(
        DeliveryPreference(key.action, key.repository, key.kind, item.value["delivery_enabled"])
        for key, item in zip(keys, entries, strict=True)
        if item is not None and type(item.value.get("delivery_enabled")) is bool
    )


def matching_preference(
    rules: tuple[DeliveryPreference, ...], action: str, kind: str,
) -> DeliveryPreference | None:
    # Rules are loaded in repository-specific, then global order.
    return next((rule for rule in rules if rule.action == action and rule.kind in (kind, "any")), None)
