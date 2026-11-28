"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import cross_module, identity, resource

# identity 含 /api/identity/... 固定路径，必须先于 resource 的 /api/{module} 动态路径注册。
ROUTERS = [identity, resource, cross_module]
