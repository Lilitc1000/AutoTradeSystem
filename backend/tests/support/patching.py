"""测试替身装配工具：运行时替换实例/模块上的方法或属性。

测试常用 ``obj.method = fake`` 注入替身，但静态类型检查会把对类方法的实例
重绑定判为方法/属性赋值错误。统一走 ``replace_attr``（属性名是变量，
不会触发 setattr 常量规则），保持运行时行为不变，也避免每个调用点散落类型抑制注释。
"""

from __future__ import annotations


def replace_attr(target: object, name: str, value: object) -> None:
    """把 ``target.name`` 运行时替换为 ``value``（测试替身注入用）。"""
    setattr(target, name, value)
