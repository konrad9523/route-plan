"""最小 GeoTIFF 读取器：只读 Copernicus DEM 30m 这类「单波段 Float32 + DEFLATE + 分块」的瓦片。

为什么自己写：
    环境里没有 rasterio / GDAL / PIL / tifffile，pip 又被 uv 锁住装不了。
    但这批瓦片的格式很简单：
        ImageWidth=ImageLength=3600, BitsPerSample=32, SampleFormat=3(IEEE float),
        Compression=8(DEFLATE) → zlib 可解, TileWidth=TileLength=1024
    用标准库 struct+zlib 配合 numpy 就够了，不引入任何依赖。

坐标：
    用 ModelPixelScale(33550) 和 ModelTiepoint(33922) 把经纬度换算成行列。
    Copernicus 的瓦片是 EPSG:4326，所以行列直接对应经纬度。

用法（作为库）：
    from dem_reader import DemTile
    t = DemTile("dem/n22e113.tif")
    print(t.elevation(114.0579, 22.5431))
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import numpy as np


class DemTile:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._parse_header()
        self._read_tiles()

    # ------------------------------------------------------------------
    def _parse_header(self) -> None:
        with open(self.path, "rb") as f:
            head = f.read(8)
            if head[:2] == b"II":
                bo = "<"
            elif head[:2] == b"MM":
                bo = ">"
            else:
                raise ValueError("不是 TIFF 文件")
            self.bo = bo
            magic, ifd_off = struct.unpack(bo + "HI", head[2:8])
            if magic != 42:
                raise ValueError(f"TIFF 版本异常: {magic}")

            f.seek(ifd_off)
            n = struct.unpack(bo + "H", f.read(2))[0]
            tags: dict[int, tuple[int, int, bytes]] = {}
            for _ in range(n):
                e = f.read(12)
                tag, typ, cnt = struct.unpack(bo + "HHI", e[:8])
                tags[tag] = (typ, cnt, e[8:12])

            def scalar(t: int, default=None):
                if t not in tags:
                    return default
                typ, cnt, val = tags[t]
                if typ == 3:      # SHORT
                    return struct.unpack(bo + "H", val[:2])[0]
                if typ == 4:      # LONG
                    return struct.unpack(bo + "I", val[:4])[0]
                return default

            def array(t: int, fmt: str):
                """读 count>1 的数组，值存在偏移处。"""
                if t not in tags:
                    return []
                typ, cnt, val = tags[t]
                size = {"H": 2, "I": 4, "d": 8}[fmt]
                if cnt * size <= 4:
                    raw = val[: cnt * size]
                else:
                    off = struct.unpack(bo + "I", val[:4])[0]
                    cur = f.tell()
                    f.seek(off)
                    raw = f.read(cnt * size)
                    f.seek(cur)
                return list(struct.unpack(bo + fmt * cnt, raw))

            self.width = scalar(256)
            self.height = scalar(257)
            self.bits = scalar(258, 32)
            self.compression = scalar(259, 1)
            self.sample_format = scalar(339, 1)
            self.predictor = scalar(317, 1)
            self.tile_w = scalar(322) or self.width
            self.tile_h = scalar(323) or self.height
            self.nodata = -9999.0

            self.tile_offsets = array(324, "I")
            self.tile_counts = array(325, "I")

            # 地理参考
            scale = array(33550, "d")     # (scaleX, scaleY, scaleZ)
            tie = array(33922, "d")       # (i, j, k, x, y, z)
            if len(scale) >= 2 and len(tie) >= 6:
                self.scale_x = scale[0]
                self.scale_y = scale[1]
                self.tie_i, self.tie_j = tie[0], tie[1]
                self.tie_x, self.tie_y = tie[3], tie[4]
            else:
                raise ValueError("缺少地理参考标签，无法定位")

        if self.bits != 32 or self.sample_format != 3:
            raise ValueError(f"只支持 Float32 单波段，实际 bits={self.bits} "
                             f"format={self.sample_format}")
        if self.compression not in (1, 8):
            raise ValueError(f"只支持未压缩或 DEFLATE，实际 compression={self.compression}")

        self.tiles_across = (self.width + self.tile_w - 1) // self.tile_w
        self.tiles_down = (self.height + self.tile_h - 1) // self.tile_h

    # ------------------------------------------------------------------
    @staticmethod
    def _undiff_and_unshuffle(u8: "np.ndarray", rows: int, cols: int) -> "np.ndarray":
        """还原 TIFF Predictor=3（浮点水平差分）编码。

        Copernicus 的瓦片用 Predictor=3：
          编码时：float32 的 4 个字节被拆成 4 个「字节平面」，再做行内水平差分
          解码时：先按行做累积和还原差分，再把 4 个平面交错回去
        不做这一步，读出来就是 1e29 这种垃圾值（一开始就踩了这个坑）。
        """
        stride = cols * 4
        view = u8.reshape(rows, stride)
        # 1) 还原水平差分（按字节累积）
        view = np.cumsum(view, axis=1, dtype=np.uint8)
        # 2) 平面 -> 交错。注意平面顺序要【倒序】：
        #    实测只有 perm=(3,2,1,0) 能得到合理高程（p50≈4m, max≈309m），
        #    正序读出来是 3.4e38 这种 float32 极值垃圾。
        planes = view.reshape(rows, 4, cols)[:, [3, 2, 1, 0], :]
        inter = np.ascontiguousarray(planes.transpose(0, 2, 1))
        return inter.copy().view(np.float32).reshape(-1)

    def _read_tiles(self) -> None:
        arr = np.full((self.height, self.width), np.nan, dtype=np.float32)
        raw = self.path.read_bytes()
        for idx, (off, cnt) in enumerate(zip(self.tile_offsets, self.tile_counts)):
            cy, cx = divmod(idx, self.tiles_across)
            buf = raw[off: off + cnt]
            if self.compression == 8:
                buf = zlib.decompress(buf)

            th = min(self.tile_h, self.height - cy * self.tile_h)
            tw = min(self.tile_w, self.width - cx * self.tile_w)
            expect_full = self.tile_h * self.tile_w * 4

            if len(buf) == expect_full:
                decoded = buf
                rows_used, cols_used = self.tile_h, self.tile_w
            elif len(buf) == th * tw * 4:
                decoded = buf
                rows_used, cols_used = th, tw
            else:
                # 尺寸对不上，跳过（保持 NaN）
                continue

            if self.predictor == 3:
                u8 = np.frombuffer(decoded, dtype=np.uint8).copy()
                tile = self._undiff_and_unshuffle(u8, rows_used, cols_used)
                if rows_used != th or cols_used != tw:
                    tile = tile.reshape(rows_used, cols_used)[:th, :tw]
                else:
                    tile = tile.reshape(rows_used, cols_used)
            else:
                tile = np.frombuffer(decoded, dtype=np.float32).reshape(rows_used, cols_used)
                if rows_used != th or cols_used != tw:
                    tile = tile[:th, :tw]

            arr[cy * self.tile_h: cy * self.tile_h + th,
                cx * self.tile_w: cx * self.tile_w + tw] = tile
        # Copernicus 的 nodata 用 -9999，另外偶见 float32 极值
        arr[(arr < -1000) | (arr > 1e6)] = np.nan
        self.data = arr

    # ------------------------------------------------------------------
    def elevation(self, lon: float, lat: float) -> float:
        """返回该经纬度的高程（米）；瓦片外或无效值返回 NaN。"""
        col = (lon - self.tie_x) / self.scale_x + self.tie_i
        row = (self.tie_y - lat) / self.scale_y + self.tie_j
        c = int(round(col))
        r = int(round(row))
        if 0 <= r < self.height and 0 <= c < self.width:
            v = float(self.data[r, c])
            return v
        return float("nan")

    def elevation_batch(self, lons, lats):
        cols = np.rint((np.asarray(lons) - self.tie_x) / self.scale_x + self.tie_i).astype(np.int64)
        rows = np.rint((self.tie_y - np.asarray(lats)) / self.scale_y + self.tie_j).astype(np.int64)
        np.clip(cols, 0, self.width - 1, out=cols)
        np.clip(rows, 0, self.height - 1, out=rows)
        out = np.full(len(cols), np.nan, dtype=np.float32)
        out[:] = self.data[rows, cols]
        return out

    # ------------------------------------------------------------------
    def box_mean(self, k: int = 2) -> "np.ndarray":
        """盒式平滑（窗口 (2k+1)²），用积分图实现，O(1)/像素。

        为什么需要：
            Copernicus 30m 在城市是地表模型，相邻像元可能差 10-20 m（建筑/树冠）。
            直接取最近像元去算短边坡度会得到 139% 这种荒谬值。
            先做平滑再采样，坡度的极端值才会收敛到合理量级。

        注意用均值而不是中值：中值无法用积分图加速，
        而广东有 1450 万个折线点要采样，必须保持 O(1)。
        """
        k = max(1, int(k))
        a = np.nan_to_num(self.data, nan=0.0).astype(np.float64)
        valid = np.isfinite(self.data).astype(np.float64)
        # 积分图，四周补零
        sa = np.zeros((a.shape[0] + 1, a.shape[1] + 1))
        sv = np.zeros_like(sa)
        sa[1:, 1:] = a.cumsum(0).cumsum(1)
        sv[1:, 1:] = valid.cumsum(0).cumsum(1)

        r0 = np.clip(np.arange(a.shape[0]) - k, 0, a.shape[0])
        r1 = np.clip(np.arange(a.shape[0]) + k + 1, 0, a.shape[0])
        c0 = np.clip(np.arange(a.shape[1]) - k, 0, a.shape[1])
        c1 = np.clip(np.arange(a.shape[1]) + k + 1, 0, a.shape[1])

        def rect(s, rr0, rr1, cc0, cc1):
            return (s[rr1][:, cc1] - s[rr0][:, cc1]
                    - s[rr1][:, cc0] + s[rr0][:, cc0])

        num = rect(sa, r0, r1, c0, c1)
        den = rect(sv, r0, r1, c0, c1)
        with np.errstate(invalid="ignore", divide="ignore"):
            out = np.where(den > 0, num / den, np.nan)
        return out.astype(np.float32)

    def elevation_batch_on(self, grid: "np.ndarray", lons, lats):
        """在给定的平滑栅格上批量取高程。"""
        cols = np.rint((np.asarray(lons) - self.tie_x) / self.scale_x + self.tie_i).astype(np.int64)
        rows = np.rint((self.tie_y - np.asarray(lats)) / self.scale_y + self.tie_j).astype(np.int64)
        np.clip(cols, 0, self.width - 1, out=cols)
        np.clip(rows, 0, self.height - 1, out=rows)
        return grid[rows, cols]

    def bbox(self) -> tuple[float, float, float, float]:
        west = self.tie_x - self.tie_i * self.scale_x
        north = self.tie_y + self.tie_j * self.scale_y
        east = west + self.width * self.scale_x
        south = north - self.height * self.scale_y
        return (west, south, east, north)


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    t = DemTile(sys.argv[1] if len(sys.argv) > 1 else "dem/n22e113.tif")
    print(f"尺寸 {t.width} x {t.height}  块 {t.tiles_across}x{t.tiles_down}"
          f"  scale {t.scale_x} / {t.scale_y}")
    print(f"范围 {t.bbox()}")
    valid = np.isfinite(t.data)
    print(f"有效像元 {valid.sum():,} / {t.data.size:,}  "
          f"高程 {np.nanmin(t.data):.0f} ~ {np.nanmax(t.data):.0f} m")
    for name, lon, lat in [("深圳市民中心", 114.0579, 22.5431),
                           ("梧桐山主峰", 114.2273, 22.5819),
                           ("大南山", 113.9264, 22.5717),
                           ("盐田山区", 114.2000, 22.5000)]:
        print(f"  {name:<10} {t.elevation(lon, lat):>8.1f} m")