"""v3.9 ChatGPT Voice Mode 同款「单色墨雾语音球」实时渲染引擎（纯 NumPy 向量化 FBM 云雾着色器）。

严格融合《4墨雾语音球___ChatGPT_Voice_Mode.html》质感与实拍参考视频 4 态动效：
1. 材质与待机（idle · 00:00–00:06）：
   - 纯净黑白墨雾胶片灰阶（RGB 24~234，无塑料感渐变、无廉价霓虹）；
   - 上半部丝绒炭墨、下半部柔润珍珠银灰，中间自然流动的柔白云雾带；
   - 待机时自由非周期性随机慢漂 + 轻柔角度漫游。
2. 用户说话 / 倾听（listening · 00:07–00:18）：
   - 随真实麦克风声压（audio_level）让柔白云雾层丝滑向上涌起并伴随宽幅水波律动；
   - 球体随音节轻巧呼吸脉冲，说完后自然弹性回落。
3. AI 思考（thinking · 00:19–00:26）：
   - 经典 ChatGPT 思考漩涡：墨云与亮银新月沿对角线连续旋转公转 + 中心微旋涡卷动，极具辨识度。
4. AI 说话（speaking · 00:27–00:34）：
   - 随 TTS 播报声波高能对流：显著的拱形/碗形云脊起伏 + 向上喷涌的干冰雾柱 + 跟随音节的弹性扩张。
5. 操控执行 / 暂停 / 急停（acting / paused / stopped）：
   - 保持高级单色美学，用节奏感、流速与克制边缘环清晰区分状态。
"""

from __future__ import annotations

import math
from typing import Tuple

import numpy as np
from PySide6.QtGui import QImage


def _smoothstep(e0: float, e1: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - e0) / max(1e-6, (e1 - e0)), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _vnoise(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """向量化 2D 连续平滑值噪声 [0, 1]（无明显网格硬边，~0.25ms/次）。"""
    ix = np.floor(x)
    iy = np.floor(y)
    fx = x - ix
    fy = y - iy
    ux = fx * fx * (3.0 - 2.0 * fx)
    uy = fy * fy * (3.0 - 2.0 * fy)

    def _h(a: np.ndarray, b: np.ndarray) -> np.ndarray:
        s = np.sin(a * np.float32(127.1) + b * np.float32(311.7)) * np.float32(43758.5453)
        return s - np.floor(s)

    a = _h(ix, iy)
    b = _h(ix + np.float32(1.0), iy)
    c = _h(ix, iy + np.float32(1.0))
    d = _h(ix + np.float32(1.0), iy + np.float32(1.0))
    return (a * (np.float32(1.0) - ux) + b * ux) * (np.float32(1.0) - uy) + (
        c * (np.float32(1.0) - ux) + d * ux
    ) * uy


def _fbm3(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """三阶旋转分形布朗运动（与 HTML OCT_ROT = [0.8,-0.6; 0.6,0.8] 完全同源）。"""
    v = np.float32(0.54) * _vnoise(x, y)
    x2 = np.float32(0.80) * x - np.float32(0.60) * y
    y2 = np.float32(0.60) * x + np.float32(0.80) * y
    v += np.float32(0.30) * _vnoise(x2 * np.float32(2.03) + np.float32(13.7), y2 * np.float32(2.03) + np.float32(29.3))
    x3 = np.float32(0.80) * x2 - np.float32(0.60) * y2
    y3 = np.float32(0.60) * x2 + np.float32(0.80) * y2
    v += np.float32(0.16) * _vnoise(x3 * np.float32(2.03) + np.float32(7.1), y3 * np.float32(2.03) + np.float32(19.4))
    return v


def _smooth_damp(cur: float, target: float, dt: float, tau_up: float, tau_down: float) -> float:
    tau = tau_up if target > cur else tau_down
    alpha = 1.0 - math.exp(-dt / max(0.01, tau))
    return cur + (target - cur) * alpha


class InkMistOrbEngine:
    """ChatGPT 单色墨雾语音球物理状态机 + 高速 NumPy 着色器渲染器。"""

    def __init__(self, resolution: int = 84) -> None:
        self.res = max(48, int(resolution))
        lin = np.linspace(-0.5, 0.5, self.res, dtype=np.float32)
        gx, gy = np.meshgrid(lin, lin)
        # Qt 图像 y 轴向下，翻转使 +y 朝球体上方（对齐 GLSL 坐标约定）
        gy = -gy
        r = np.hypot(gx, gy)
        aa = np.float32(2.0 / self.res)
        alpha = np.clip((np.float32(0.496) - r) / aa, 0.0, 1.0)

        self._inside = alpha > np.float32(0.002)
        self._px = gx[self._inside]
        self._py = gy[self._inside]
        self._pr = r[self._inside]
        self._p_alpha_u8 = np.clip(alpha[self._inside] * np.float32(255.0), 0, 255).astype(np.uint8)

        # 预计算极微弱静态雾纸胶片颗粒（防 8-bit 灰阶色带，运行期 0 耗时）
        rng = np.random.default_rng(2026)
        self._grain = ((rng.random(self._px.shape[0], dtype=np.float32) - np.float32(0.5)) * np.float32(0.014)).astype(
            np.float32
        )
        self._buf = np.zeros((self.res, self.res, 4), dtype=np.uint8)

        # 连续物理动效状态量
        self.flow_phase: float = 1.2
        self.wander_t: float = 0.0
        self.angle: float = -0.18
        self.angular_vel: float = 0.0
        self.level: float = 0.0
        self.prev_level: float = 0.0
        self.energy: float = 0.08
        self.swirl: float = 0.0
        self.agitation: float = 0.0
        self.horizon_lift: float = 0.0
        self.scale: float = 1.0
        self.scale_vel: float = 0.0
        self.rebound_t: float = -1.0
        self._was_user_speaking: bool = False
        self._speak_hold: float = 0.0
        self._breath_phase: float = 0.0

    def step(self, dt: float, state: str, raw_audio_level: float) -> Tuple[QImage, float]:
        """推进一帧物理动效并渲染 `ARGB32` 墨雾球图像，返回 `(QImage, current_scale)`。"""
        dt = max(0.004, min(0.055, float(dt)))
        lvl_in = max(0.0, min(1.0, float(raw_audio_level)))
        self.wander_t += dt
        self._breath_phase += dt * 0.92
        wt = self.wander_t

        # ── 按 6 种状态精准编排目标物理参数（严格对齐参考视频） ───────────
        target_level = lvl_in
        target_energy = 0.09
        target_swirl = 0.0
        target_agitation = 0.0
        target_lift = 0.0
        target_ang_vel = 0.0
        target_scale = 1.0 + math.sin(self._breath_phase) * 0.006

        # 非周期性自然随机漂移（4 频正弦叠加，永不单调循环）
        wander = (
            math.sin(wt * 0.19 + 0.4) * 0.36
            + math.sin(wt * 0.31 + 1.9) * 0.28
            + math.sin(wt * 0.49 + 3.1) * 0.22
            + math.sin(wt * 0.73 + 0.8) * 0.14
        )

        if state == "listening":
            # 用户说话时球体专注向内平滑缩小（~0.83~0.90x），不说话时柔顺弹回原尺寸 1.00x！
            speaking_now = lvl_in > 0.055
            if speaking_now:
                self._was_user_speaking = True
                self._speak_hold = 0.24
                self.rebound_t = -1.0
            elif self._was_user_speaking:
                self._speak_hold = max(0.0, self._speak_hold - dt)
                if self._speak_hold <= 0.0:
                    self._was_user_speaking = False
                    self.rebound_t = 0.0
            eff_l = max(lvl_in, 0.14 if self._was_user_speaking else 0.03)
            target_level = eff_l
            target_energy = 0.16 + eff_l * 0.56
            target_lift = 0.02 + eff_l * 0.16
            target_ang_vel = wander * (0.28 + eff_l * 0.45)
            if self._was_user_speaking:
                # 声音越大/说话越清晰，球体向内收敛越明显（0.82x ~ 0.90x）
                target_scale = max(0.81, 0.905 - eff_l * 0.095)
            else:
                target_scale = 1.0 + math.sin(self._breath_phase) * 0.007

        elif state == "thinking":
            # 参考视频 00:19–00:26：极具辨识度的对角线公转墨雾漩涡 + 亮银新月环扫
            pulse = 0.5 + 0.5 * math.sin(wt * 2.1)
            target_level = 0.22 + pulse * 0.16
            target_energy = 0.58 + pulse * 0.18
            target_swirl = 1.35 + 0.25 * math.sin(wt * 1.4)
            target_lift = 0.04 * math.sin(wt * 1.7)
            target_ang_vel = 1.38 + 0.45 * math.sin(wt * 0.9)
            target_scale = 0.99 + 0.018 * math.sin(wt * 2.4)

        elif state == "speaking":
            # AI 声音输出态：内部墨雾显著更加躁动沸腾 + 球体随实时播报响度明显变大变小（0.93x ~ 1.18x）！
            self._was_user_speaking = False
            self.rebound_t = -1.0
            # 当有实时音频 RMS 传入时直接强跟随真实响度；若某瞬为静音间隙则自然收缩到 ~0.94x
            eff_s = lvl_in if lvl_in > 0.015 else (0.12 + 0.08 * math.sin(wt * 5.2))
            target_level = eff_s
            target_energy = 1.18 + eff_s * 0.88
            target_agitation = 0.72 + eff_s * 0.95
            target_swirl = 0.62 * math.sin(wt * 3.1) + 0.48 * eff_s * math.cos(wt * 4.7)
            target_lift = 0.05 + eff_s * 0.22
            d_lvl = max(0.0, eff_s - self.prev_level) / max(0.01, dt)
            kick_dir = 1.0 if math.sin(wt * 1.45 + self.flow_phase * 0.35) >= 0 else -1.0
            target_ang_vel = wander * 1.85 + min(2.6, d_lvl * 0.45 + eff_s * 1.25) * kick_dir
            # 随声音发出的响度饱满呼吸缩放：低音量 ~0.93x，重音峰值饱满扩张至 ~1.18x！
            target_scale = 0.93 + min(0.25, eff_s * 0.27)

        elif state == "acting":
            pulse = 0.5 + 0.5 * math.sin(wt * 3.0)
            target_level = 0.26 + pulse * 0.14
            target_energy = 0.48 + pulse * 0.14
            target_swirl = 0.42
            target_lift = 0.02 + pulse * 0.05
            target_ang_vel = 0.65 + wander * 0.55
            target_scale = 1.0 + pulse * 0.016

        elif state == "paused":
            target_level = 0.02
            target_energy = 0.03
            target_ang_vel = wander * 0.08
            target_scale = 0.975

        elif state == "stopped":
            target_level = 0.02
            target_energy = 0.04
            target_lift = -0.05
            target_ang_vel = wander * 0.06
            target_scale = 0.965

        else:
            # idle：宁静随机漂浮，恢复标准 1.00x
            self._was_user_speaking = False
            target_level = 0.03 + 0.02 * math.sin(wt * 0.8)
            target_energy = 0.09
            target_ang_vel = wander * 0.30
            target_scale = 1.0 + math.sin(self._breath_phase) * 0.006

        # 平滑阻尼积分（播报态响应更灵敏，确保每个音节响度都能立刻带起球体伸缩与内部躁动）
        lvl_tau_up = 0.025 if state == "speaking" else 0.045
        lvl_tau_dn = 0.085 if state == "speaking" else 0.16
        self.level = _smooth_damp(self.level, target_level, dt, lvl_tau_up, lvl_tau_dn)
        self.prev_level = self.level
        self.energy = _smooth_damp(self.energy, target_energy, dt, 0.14, 0.42)
        self.swirl = _smooth_damp(self.swirl, target_swirl, dt, 0.18, 0.40)
        self.agitation = _smooth_damp(self.agitation, target_agitation, dt, 0.12, 0.38)
        self.horizon_lift = _smooth_damp(self.horizon_lift, target_lift, dt, 0.09, 0.28)
        self.angular_vel = _smooth_damp(self.angular_vel, target_ang_vel, dt, 0.14, 0.38)
        self.angle += self.angular_vel * dt

        convect_speed = (
            0.34
            + self.energy * 2.15
            + self.agitation * 1.45
            + (self.level * 1.15 if state == "speaking" else (self.level * 0.65 if state == "listening" else 0.0))
        )
        self.flow_phase += dt * convect_speed

        # 弹性缩放（用户说完话从缩小态柔顺回弹至 1.00x；AI 播报随响度高弹性缩放）
        if self.rebound_t >= 0.0:
            self.rebound_t += dt
            u = min(1.0, self.rebound_t / 0.38)
            if u < 0.45:
                k = u / 0.45
                start_sc = min(0.92, self.scale)
                self.scale = start_sc + (1.028 - start_sc) * (1.0 - (1.0 - k) ** 2.4)
            else:
                k = (u - 0.45) / 0.55
                settle = 1.0 - math.exp(-5.2 * k) * math.cos(k * math.pi * 1.25)
                self.scale = 1.028 + (1.0 - 1.028) * max(0.0, min(1.0, settle))
            self.scale_vel = 0.0
            if u >= 1.0:
                self.rebound_t = -1.0
                self.scale = 1.0
        else:
            stiffness = 220.0 if state == "speaking" else 145.0
            damping = 19.5 if state == "speaking" else 17.5
            force = (target_scale - self.scale) * stiffness
            self.scale_vel += (force - self.scale_vel * damping) * dt
            self.scale = max(0.78, min(1.20, self.scale + self.scale_vel * dt))

        return self._render_frame(state), self.scale

    def _render_frame(self, state: str) -> QImage:
        """向量化计算圆内墨雾像素，输出 Premultiplied ARGB32 QImage。"""
        px = self._px
        py = self._py
        r = self._pr

        # 1. 全 360° 有机旋转坐标
        ca = np.float32(math.cos(self.angle))
        sa = np.float32(math.sin(self.angle))
        spx = ca * px - sa * py
        spy = sa * px + ca * py

        flow = np.float32(self.flow_phase)
        drift_x = flow * np.float32(0.28)
        drift_y = flow * np.float32(0.18)

        # 2. 思考态中心漩涡扭曲（复刻视频 00:19–00:26 经典墨雾涡旋）
        if abs(self.swirl) > 0.02:
            tw = np.float32(self.swirl) * (np.float32(0.55) + np.float32(0.95) * np.maximum(np.float32(0.0), np.float32(0.5) - r))
            cs = np.cos(tw)
            sn = np.sin(tw)
            nx = cs * spx - sn * spy
            ny = sn * spx + cs * spy
            spx, spy = nx, ny

        # 3. 域扭曲 FBM 云雾场（AI 声音输出时叠加高频躁动湍流，同时钳位幅值保住高对比深炭墨质感）
        e_vis = min(1.15, self.energy)
        ag_vis = min(1.0, self.agitation)
        ag = np.float32(ag_vis)
        freq_boost = np.float32(1.0) + ag * np.float32(0.36)
        qx = _fbm3(spx * np.float32(1.75) * freq_boost + drift_x, spy * np.float32(1.75) * freq_boost - drift_y) - np.float32(0.5)
        qy = _fbm3(
            spx * np.float32(1.75) * freq_boost - drift_x * (np.float32(1.0) + ag * np.float32(0.45)) + np.float32(4.3),
            spy * np.float32(1.75) * freq_boost + drift_y * (np.float32(1.0) + ag * np.float32(0.45)) + np.float32(1.9),
        ) - np.float32(0.5)
        warp_amt = np.float32(0.24 + e_vis * 0.34 + self.level * 0.16 + ag_vis * 0.28)
        n = _fbm3(
            spx * np.float32(2.1) * freq_boost + qx * warp_amt,
            spy * np.float32(2.1) * freq_boost + qy * warp_amt - drift_y * np.float32(0.55 + 0.45 * ag_vis),
        )

        # 4. 校准胶片单色墨雾调色板（严格对齐 HTML RGB 25..235 质感）
        top_dark = np.float32(0.085)   # 深炭墨 #161616
        top_soft = np.float32(0.142)   # 柔边缘炭灰 #242424
        mist_v = np.float32(0.924)     # 珍珠柔白雾带 #ECECEC
        bot_hi = np.float32(0.735)     # 柔亮银灰 #BBBBBB
        bot_lo = np.float32(0.610)     # 丝绒银灰 #9C9C9C

        # 拱形云脊 + 动态波浪 + 声音输出高频翻滚涟漪（约束 y_shift，确保暗墨与亮雾始终强对比翻涌！）
        arch_mag = np.float32(min(0.58, 0.10 + e_vis * 0.34 + self.level * 0.14))
        arch = arch_mag * np.float32(math.sin(self.flow_phase * (0.78 + 0.32 * ag_vis))) * (spx * spx - np.float32(0.09))
        wave_amp = np.float32(0.024 + e_vis * 0.048 + self.level * 0.036 + ag_vis * 0.032)
        wave = wave_amp * np.sin(spx * np.float32(3.3 + 1.8 * ag_vis) + flow * np.float32(1.05 + 0.65 * ag_vis))
        if ag_vis > 0.04:
            wave = wave + np.float32(0.024 * ag_vis) * np.sin(
                spx * np.float32(6.4) - flow * np.float32(2.1) + spy * np.float32(3.2)
            )
        y_shift = np.float32(
            max(-0.08, min(0.09, -0.045 + self.horizon_lift * 0.42 + e_vis * 0.045 * math.sin(self.flow_phase * 0.65)))
        )
        y_rel = spy - (y_shift + arch + wave)
        wy = y_rel - (n - np.float32(0.5)) * np.float32(0.12 + e_vis * 0.13 + ag_vis * 0.08)

        rim = _smoothstep(0.28, 0.50, r)
        top_grad = _smoothstep(0.45, -0.04, spy)
        upper_c = top_dark + (top_soft - top_dark) * np.clip(top_grad * np.float32(0.35) + rim * np.float32(0.45), 0.0, 1.0)

        bot_grad = _smoothstep(0.06, -0.44, spy)
        lower_c = bot_hi + (bot_lo - bot_hi) * (bot_grad * np.float32(0.90))

        top_mask = _smoothstep(-0.055, 0.145, wy)
        base_v = lower_c + (upper_c - lower_c) * top_mask

        # 柔白云雾核心带 + 宽扩散柔雾
        band_w = np.float32(0.105 + 0.032 * self.level + 0.018 * e_vis)
        mist_core = np.exp(-np.square((wy + np.float32(0.018)) / band_w))
        mist_broad = np.exp(-np.square((wy + np.float32(0.035)) / (band_w * np.float32(2.05)))) * (
            np.float32(0.45) + np.float32(0.40) * n
        )
        mist_mix = np.clip(mist_core * (np.float32(0.74) + np.float32(0.24) * n) + mist_broad * np.float32(0.24), 0.0, 0.96)
        v = base_v + (mist_v - base_v) * mist_mix

        # 5. 上涌干冰雾柱（AI 说话与用户说话时显著涌入上方暗墨区，同时保留深邃黑墨纹理）
        plume_stretch = np.float32(max(0.78, 1.18 - e_vis * 0.30))
        plume_u = spx * np.float32(3.1 + e_vis * 0.65) + qx * np.float32(0.52 + e_vis * 0.34)
        plume_v = spy * plume_stretch - flow * np.float32(0.54 + e_vis * 0.58) + qy * np.float32(0.28)
        plume_raw = _fbm3(plume_u, plume_v)
        plume_reach = np.float32(0.26 + e_vis * 0.24 + self.level * 0.10)
        plume_env = _smoothstep(-0.02, 0.055, wy) * (np.float32(1.0) - _smoothstep(0.06, plume_reach, wy))
        plumes = _smoothstep(0.38 - e_vis * 0.06, 0.76 - e_vis * 0.05, plume_raw) * plume_env
        plume_col = bot_hi * np.float32(1.02 + e_vis * 0.06)
        v = v + (plume_col - v) * np.clip(plumes * np.float32(0.42 + e_vis * 0.28), 0.0, 0.72)

        # 极细静纸微粒 + 胶片黑位/高光柔钳位
        v = np.clip(v + self._grain, np.float32(0.088), np.float32(0.935))
        if state == "paused":
            # 暂停态略微柔和雾化对比度
            v = v * np.float32(0.82) + np.float32(0.12)

        # 转为 BGRA8888 (Qt Format_ARGB32 在小端 Windows 内存序为 B, G, R, A)
        gray_u8 = (v * np.float32(255.0)).astype(np.uint8)
        buf = self._buf
        buf.fill(0)
        buf[self._inside, 0] = gray_u8
        buf[self._inside, 1] = gray_u8
        buf[self._inside, 2] = gray_u8
        buf[self._inside, 3] = self._p_alpha_u8

        qimg = QImage(buf.data, self.res, self.res, self.res * 4, QImage.Format.Format_ARGB32)
        return qimg.copy()
