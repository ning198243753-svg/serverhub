# 前端源码改动（管理后台「抢购参数」页）

**这些文件属于另一个工作目录，不在本仓库的构建链里**：

```
E:\project\server-purchase\front      # Vue 3 + Vite + TS（该目录本身不是 git 仓库）
```

本仓库只托管**构建产物** `front_dist/`。为了不丢掉源码改动，这里放一份完整副本，
路径与实际项目一致，直接覆盖即可复原：

```
audit/frontend/src/views/admin/SeckillView.vue   ->  front/src/views/admin/SeckillView.vue（新增）
audit/frontend/src/router/index.ts               ->  front/src/router/index.ts（新增 admin/seckill 路由）
audit/frontend/src/layouts/AdminLayout.vue       ->  front/src/layouts/AdminLayout.vue（侧栏加「抢购参数」）
audit/frontend/src/api/endpoints.ts              ->  front/src/api/endpoints.ts（3 个接口封装）
audit/frontend/src/api/types.ts                  ->  front/src/api/types.ts（Seckill* 类型）
audit/frontend/src/api/client.ts                 ->  front/src/api/client.ts（对象型 detail 的错误文案修正）
```

复原并重新构建：

```bash
cd /e/project/server-purchase/front
cp -r /e/project/serverhub-audit/audit/frontend/src/. src/
npm run build-only                 # vite 构建
npx vue-tsc --build --force        # 类型检查（本次 0 error）
rm -rf /e/project/serverhub-audit/front_dist
cp -r dist /e/project/serverhub-audit/front_dist
# 再按 audit/deploy_phone_update.sh 部署（打包要包含 front_dist）
```

页面功能与参数对照见 `audit/ADMIN-UI-SECKILL.md`。
