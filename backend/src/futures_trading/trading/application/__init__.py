"""应用层：用例编排。

跨模块且无域实体的端口/DTO 在 kernel（``common/ports.py`` / ``common/*_dto.py``）；
以域实体为契约的 ``OrderPort``/``AccountPort`` 在 ``trading/domain/ports.py``，
回测与实盘分别提供实现，domain 代码零改动。
"""
