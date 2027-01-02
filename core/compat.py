"""旧工作流和插件的可选参数适配，在进入有副作用的调用前完成。"""

import inspect


def _parameters(fn):
    target = getattr(fn, "side_effect", None)
    try:
        return inspect.signature(target if callable(target) else fn).parameters
    except (TypeError, ValueError):
        return {}


def declares_option(fn, name):
    """需要真正执行的钩子必须由实现显式声明，仅接受 **kwargs 不能保证调用它。"""
    parameter = _parameters(fn).get(name)
    return parameter is not None and parameter.kind in (parameter.POSITIONAL_OR_KEYWORD, parameter.KEYWORD_ONLY)


def call_compatible(fn, *args, **options):
    """绝不因内部 TypeError 对同一外部动作执行第二次。"""
    params = _parameters(fn)
    if not any(p.kind == p.VAR_KEYWORD for p in params.values()):
        options = {k: v for k, v in options.items() if k in params
                   and params[k].kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                          inspect.Parameter.KEYWORD_ONLY)}
    return fn(*args, **options)
