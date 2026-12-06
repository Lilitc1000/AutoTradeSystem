"""vulture 白名单：只声明“框架 / 协议会隐式使用”的符号。

边界：
- 本文件不参与业务运行，也不得写业务逻辑；vulture 通过 ``_.name`` 形式
  把条目视为“已使用”。
- 只放 ``[tool.vulture].ignore_decorators`` 覆盖不到的框架约定；新增条目
  必须写清来源（哪个框架通过反射/约定访问）。
- 不得用本文件隐藏业务死代码。发现真实死代码应删除或登记到 G-01 批次，
  而不是加到白名单。

复核：``cd backend && .venv/bin/vulture src vulture_whitelist.py``。
"""

# pydantic v2 / pydantic-settings：配置项通过类属性反射读取，静态分析看不到访问。
_.model_config
_.model_fields

# Redis 协议签名：SubscriptionClient.set(..., ex=<ttl>) 的 ex 是 redis-py 的 TTL
# 关键字参数，调用方以 ex= 传入（重命名会破坏 Protocol 关键字调用契约），协议存根
# 的函数体为 ...，静态分析看不到参数使用。保留签名，登记到此白名单。
_.ex
