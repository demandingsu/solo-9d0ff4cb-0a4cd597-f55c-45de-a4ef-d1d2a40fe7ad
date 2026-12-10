"""旧光盘扫描册服务：ZIP 页名编码校对 + 跨页共享块二进制留档包。

模块：
- zipx：流式 ZIP 解析 / CRC 校验 / UTF-8 重写；
- archive：LDARCPK1 留档包格式、最优基准选择、严格校验与还原；
- multipart：流式 multipart 解析（文件直接落盘）；
- webapp：纯标准库 WSGI 应用；
- server：入口（有 waitress 用 waitress，否则回退 wsgiref）。
"""
