# CH 缓存与 A1 v3 路网兼容修复

- 日期：2026-12-03
- 影响文件：`a3-runtime/workspaces/A3_性能/05_CH/cpp/ch_c_api.cpp`、`.a3-route-build/ch_cpp.dll`

## 现象

迁移到 A1 v3 路网后，第一次 CH 查询会现场预处理约 98 秒，第二次才恢复到 300 ms 左右。项目里已经有 88 MB 的 CH 缓存，缓存键和文件都能对上。

## 根因

A1 v3 的 `edges.edge_order` 是**全局源图编号**，导航图只保留 10 类道路（852,800 条），但 `edge_order` 最大值到 2,302,450。

C++ 的 `load_cache()` 在校验非捷径弧时要求：

```cpp
arc.original_edge_id >= 0 && arc.original_edge_id < expected_edges
```

`expected_edges` 是导航图边数 852,800。缓存中有 480,968 条原始边的 `original_edge_id` 大于这个值，于是合法缓存被判定为损坏，`ch_graph_create_cached()` 每次都走现场预处理并重写缓存。

旧库的 `edge_order` 是 0..852,799 的紧凑编号，所以以前不会触发。

## 修复

在 `ch_c_api.cpp` 的缓存校验里去掉 `original_edge_id` 的上界，只保留非负校验：

```cpp
(!is_shortcut && (arc.left != -1 || arc.right != -1 || arc.original_edge_id < 0))
```

其余校验（magic、版本、节点/边数、键、rank、弧结构、文件大小）保持不变。

重新编译：

```powershell
call "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"
cl /nologo /std:c++17 /O2 /EHsc /LD /DNDEBUG /utf-8 /I"." ch_c_api.cpp ch.cpp /link /OUT:ch_cpp.dll
```

替换 `.a3-route-build/ch_cpp.dll`，旧 DLL 备份为 `ch_cpp.dll.bak-20261203`。

## 验证结果

- 首次 CH（最短）：实际耗时 1.38–1.52 秒，`preprocess_ms = 0`，`cache_load_ms ≈ 850–905 ms`
- 第二次 CH：约 311 ms
- 不指定缓存目录时，项目 `data/ch-cache/g4-guangdong-ch-<key>.cache` 会被自动复制并成功加载

## 给 A3 的同步项

`a3-runtime/` 在 `.gitignore` 里，源码改动不会进版本库。A3 需要把上面这处校验修改合并回他们的 CH 源码，并在下一次生成 A1 v3 数据包时一起重编 `ch_cpp.dll`；否则换机器/重新打包后又会出现“首次 CH 预处理 100 秒”。
