"""Offline request bounds for one homogeneous paired run per scenario and repeat."""

from .engine import ROUTES
from .llm_benchmark import TRAJECTORY_SETTINGS
from .llm_checkpoint import default_request_limit_per_scenario
from .schemas import ROLES


def balanced_request_bounds(triggers: tuple[str, ...], per_trigger: int, *,
                            transport_retries: int = 1, repeats: int = 1) -> dict:
    """Conservatively allow every selected specialist into one discussion round."""
    if (not triggers or any(kind not in ROUTES for kind in triggers) or len(set(triggers)) != len(triggers)
            or type(per_trigger) is not int or per_trigger <= 0 or type(repeats) is not int or repeats <= 0
            or type(transport_retries) is not int or not 1 <= transport_retries <= 4):
        raise ValueError("触发类型、配额、重复次数或重试上限无效。")
    if set(TRAJECTORY_SETTINGS) != {"B0", "B1", "B3", "A1", "A3", "A4"} or TRAJECTORY_SETTINGS["B0"]:
        raise ValueError("配对轨迹已变更，需重新核对请求上界。")
    by_trigger = {}
    for kind in triggers:
        calls = 1  # B0 uses one general reviewer. B2 reads B3's trace.
        for method, config in TRAJECTORY_SETTINGS.items():
            if method == "B0":
                continue
            routing = config.get("routing", "event")
            discussion = config.get("discussion", True)
            if (config.keys() - {"routing", "discussion"} or routing not in ("fixed", "event")
                    or type(discussion) is not bool):
                raise ValueError("无法核对配对策略的调用上界。")
            specialists = ROLES if routing == "fixed" else ROUTES[kind]
            calls += len(specialists) * (2 if discussion else 1)
        by_trigger[kind] = calls * (1 + transport_retries)
    default = default_request_limit_per_scenario({"transport_retries": transport_retries})
    if max(by_trigger.values()) > default:
        raise ValueError("按触发类型测算的请求上界超过当前默认预算。")
    units = per_trigger * repeats
    return {
        "by_trigger": by_trigger,
        "default_request_limit": default * units * len(triggers),
        "routed_request_bound": sum(by_trigger.values()) * units,
        "planned_trajectories": len(TRAJECTORY_SETTINGS) * units * len(triggers),
    }
