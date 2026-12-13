import math
import threading

import numpy as np
import pygame


class NCSVisualizer:
    COLORS = {
        "drumstep": [
            1.0, 0.0, 0.0,
            0.6, 0.0, 0.0,
        ],
        "indieDance": [
            1.0, 0.647, 0.0,
            0.85, 0.35, 0.0,
        ],
        "house": [
            1.0, 1.0, 0.0,
            0.85, 0.75, 0.0,
        ],
        "trap": [
            0.478, 0.992, 0.251,
            0.25, 0.80, 0.35,
        ],
        "glitchHop": [
            0.2, 0.9, 0.5,
            0.6, 1.0, 0.8,
        ],
        "melodicDubstep": [
            0.227, 1.0, 0.945,
            0.1, 0.75, 0.9,
        ],
        "dubstep": [
            0.118, 0.463, 1.0,
            0.15, 0.30, 0.80,
        ],
        "futureHouse": [
            0.15, 0.0, 0.5,
            0.6, 0.2, 1.0,
        ],
        "futureBass": [
            0.584, 0.439, 1.0,
            0.65, 0.2, 1.0,
        ],
        "drumAndBass": [
            1.0, 0.196, 0.969,
            0.75, 0.05, 0.65,
        ],
        "angelcore": [
            1.0, 1.0, 1.0,
            1.0, 0.6, 0.85,
        ],
        "electronic": [
            1.0, 1.0, 1.0,
            0.85, 0.85, 0.85,
        ],
        "miscellaneous": [
            0.0, 0.0, 0.0,
            0.0, 0.0, 0.0,
        ],
    }

    def __init__(
        self,
        window_size=600,
        render_size=400,
        dot_count=64,
        fps=30,
        *,
        listening_scale=1.065,
        speech_reaction=0.085,
        speech_response=(9, 5),
    ):
        pygame.display.init()

        self.window_size = int(window_size)
        self.size = int(render_size)
        self.dot_count = int(dot_count)
        self.fps = int(fps)
        self.listening_scale = listening_scale
        self.speech_reaction = speech_reaction
        self.speech_attack, self.speech_release = speech_response

        self.screen = pygame.display.set_mode(
            (self.window_size, self.window_size)
        )

        pygame.display.set_caption("J.A.R.V.I.S.")

        self.running = False
        self.demo_mode = True

        self._lock = threading.Lock()

        self._amplitude = 0.0
        self._listening = False
        self._waiting = False
        self._inverted = False

        self._preset = "electronic"

        self._target_color = (
            np.array(
                self.COLORS[self._preset],
                dtype=np.float32,
            ) * 255.0
        )

        self.color = self._target_color.copy()

        self._separate_glow = 0.0
        self._target_separate_glow = 0.0

        self.amp = 0.0
        self._speech_envelope = 0.0
        self._listening_blend = 0.0
        self.scale = 1.0
        self.time = 0.0
        self.noise_time = 0.0
        self.noise = None
        self.seed = 17
        self.listening = False
        self.waiting_motion = 0.0

        self._track_handler = None

        self.canvas = pygame.Surface(
            (self.size, self.size)
        ).convert()

        self.inverted_canvas = self.canvas.copy()
        self.black_mask = self.canvas.copy()
        self.black_canvas = self.canvas.copy()

        self.output = pygame.Surface(
            (self.window_size, self.window_size)
        ).convert()

        small = max(32, self.size // 5)

        self.glow_small = pygame.Surface(
            (small, small)
        ).convert()

        self.glow = self.canvas.copy()

        self.density = np.zeros(
            (self.size, self.size),
            dtype=np.float32,
        )

        axis = (
            np.arange(
                self.dot_count,
                dtype=np.float32,
            ) + 0.5
        ) / self.dot_count

        self.u, self.v = np.meshgrid(axis, axis)

        self.base_x = (
            self.u * 0.9 - 0.45
        ).ravel()

        self.base_y = (
            self.v * 0.9 - 0.45
        ).ravel()

        self.field_size = 24

        coarse = np.linspace(
            0,
            1,
            self.field_size,
            dtype=np.float32,
        )

        self.field_x, self.field_y = np.meshgrid(
            coarse * 4,
            coarse * 4,
        )

        pos = axis * (self.field_size - 1)

        self.i0 = np.floor(pos).astype(np.int32)

        self.i1 = np.minimum(
            self.i0 + 1,
            self.field_size - 1,
        )

        self.fraction = (pos - self.i0).astype(np.float32)

    def set_amplitude(self, value):
        value = float(value)

        if not math.isfinite(value):
            value = 0.0

        with self._lock:
            self._amplitude = min(
                1.0,
                max(0.0, value),
            )

    def set_listening(self, enabled):
        with self._lock:
            self._listening = bool(enabled)

    def set_waiting(self, enabled):
        with self._lock:
            self._waiting = bool(enabled)

    def set_color(self, preset):
        if preset not in self.COLORS:
            raise ValueError(
                f"Неизвестный пресет: {preset}. "
                f"Доступны: {', '.join(self.COLORS)}"
            )

        with self._lock:
            self._preset = preset

            self._target_color = (
                np.array(
                    self.COLORS[preset],
                    dtype=np.float32,
                ) * 255.0
            )

            self._target_separate_glow = (
                1.0
                if preset == "angelcore"
                else 0.0
            )

    def cycle_color(self, direction=1):
        presets = tuple(self.COLORS)

        with self._lock:
            current = self._preset

        index = presets.index(current)
        next_index = (index + direction) % len(presets)

        preset = presets[next_index]

        self.set_color(preset)

        print(f"Цвет: {preset}")

    def set_inversion(self, enabled=None):
        with self._lock:
            if enabled is None:
                self._inverted = not self._inverted
            else:
                self._inverted = bool(enabled)

    def set_track_handler(self, handler):
        if handler is not None and not callable(handler):
            raise TypeError(
                "Обработчик трека должен быть функцией"
            )

        with self._lock:
            self._track_handler = handler

    def _request_track(self):
        with self._lock:
            handler = self._track_handler

        if handler is None:
            print(
                "Трек не подключён. "
                "Используй set_track_handler()."
            )
            return

        try:
            result = handler()

            if result is False:
                print("Ассистент занят")
            else:
                print(
                    "Запрошено воспроизведение трека"
                )

        except Exception as error:
            print(
                f"Ошибка запуска трека: {error!r}"
            )

    @staticmethod
    def _fade(t):
        return (
            t * t * t
            * (t * (t * 6 - 15) + 10)
        )

    def _perlin(self, x, y, z, seed):
        xi = np.floor(x).astype(np.int64)
        yi = np.floor(y).astype(np.int64)
        zi = int(math.floor(z))

        dx = x - xi
        dy = y - yi
        dz = z - zi

        sx = self._fade(dx)
        sy = self._fade(dy)
        sz = self._fade(dz)

        result = np.zeros_like(
            x,
            dtype=np.float32,
        )

        for oz in (0, 1):
            for oy in (0, 1):
                for ox in (0, 1):
                    h = (
                        ((xi + ox) * 501125321)
                        ^ ((yi + oy) * 1136930381)
                    )

                    h = (
                        h
                        ^ ((zi + oz) * 1720413743)
                        ^ seed
                    )

                    h = (
                        h * 668265261
                    ) & 0xFFFFFFFF

                    h = (
                        h ^ (h >> 15)
                    ) & 15

                    px = dx - ox
                    py = dy - oy
                    pz = dz - oz

                    a = np.where(
                        h < 8,
                        px,
                        py,
                    )

                    b = np.where(
                        h < 4,
                        py,
                        np.where(
                            (h == 12) | (h == 14),
                            px,
                            pz,
                        ),
                    )

                    gradient = (
                        np.where(
                            (h & 1) == 0,
                            a,
                            -a,
                        )
                        + np.where(
                            (h & 2) == 0,
                            b,
                            -b,
                        )
                    )

                    weight = (
                        (sx if ox else 1 - sx)
                        * (sy if oy else 1 - sy)
                        * (sz if oz else 1 - sz)
                    )

                    result += gradient * weight

        return result

    def _noise(self, t):
        field = np.zeros_like(self.field_x)

        amplitudes = (
            1 / 1.75,
            0.5 / 1.75,
            0.25 / 1.75,
        )

        for octave, amplitude in enumerate(amplitudes):
            frequency = 1.5 ** octave

            field += self._perlin(
                self.field_x * frequency,
                self.field_y * frequency,
                t * frequency,
                self.seed + octave,
            ) * amplitude

        f = self.fraction

        horizontal = (
            field[:, self.i0] * (1 - f)
            + field[:, self.i1] * f
        )

        interpolated = (
            horizontal[self.i0, :] * (1 - f[:, None])
            + horizontal[self.i1, :] * f[:, None]
        )

        return interpolated.ravel() * 0.288

    def _positions(self, noise):
        x = self.base_x + noise
        y = self.base_y + noise
        z = (noise + 0.144) * self.amp * 0.4

        radial = np.sqrt(x * x + y * y)

        push = (
            1
            + 0.45 * np.maximum(
                0,
                1 - radial / 0.8,
            )
        )

        x = x * push
        y = y * push

        distance = np.maximum(
            np.sqrt(x * x + y * y + z * z),
            1e-7,
        )

        reaction = self.speech_reaction + (0.05 - self.speech_reaction) * self._listening_blend

        radius = (
            0.6 + self.amp * reaction
        ) * self.scale

        clipped = np.minimum(
            radius,
            distance,
        )

        feather = (
            (self.amp + 3) ** 2
            * (45 / 1568)
        )

        strength = (
            1
            - np.clip(
                (
                    clipped
                    - (radius - feather)
                ) / feather,
                0,
                1,
            )
        )

        multiplier = (
            clipped
            + strength * (radius - clipped)
        ) / distance

        return (
            x * multiplier,
            y * multiplier,
        )

    def update(self, dt):
        """Плавно обновляет голосовую огибающую, частицы и переходы состояний."""
        self.time += dt

        with self._lock:
            target = self._amplitude
            self.listening = self._listening
            waiting = self._waiting

            target_color = self._target_color.copy()

            target_separate_glow = (
                self._target_separate_glow
            )

        if self.demo_mode:
            beat = max(
                0,
                math.sin(self.time * 5.2),
            ) ** 12

            target = (
                0.10
                + 0.75 * beat
                + 0.05
                * math.sin(self.time * 1.3) ** 2
            )

        speed = self.speech_attack if target > self._speech_envelope else self.speech_release

        self._speech_envelope += (target - self._speech_envelope) * (1 - math.exp(-speed * dt))

        self.amp += (
            self._speech_envelope - self.amp
        ) * (1 - math.exp(-14 * dt))

        transition = (
            1 - math.exp(-4 * dt)
        )
        self._listening_blend += (float(self.listening) - self._listening_blend) * transition

        if not waiting:
            # Медленное дыхание кольца, поверх которого накладывается голос.
            target_scale = 1.0 + (self.listening_scale - 1.0) * self._listening_blend
            target_scale += 0.012 * math.sin(self.time * 1.5)
            self.scale += (target_scale - self.scale) * transition

        self.color += (
            target_color - self.color
        ) * transition

        self._separate_glow += (
            target_separate_glow
            - self._separate_glow
        ) * transition

        self.waiting_motion += (float(waiting) - self.waiting_motion) * transition
        self.noise_time += dt * (0.28 + self.amp * 0.65) * (1 - self.waiting_motion)
        self.noise = self._noise(self.noise_time)

        x, y = self._positions(self.noise)

        if self.waiting_motion > 0.001:
            # Частицы движутся вдоль кольца, сохраняя расстояние до центра.
            angle = np.arctan2(y, x)
            offset = 0.035 * self.waiting_motion * np.sin(angle * 9 - self.time * 30)
            cos_offset, sin_offset = np.cos(offset), np.sin(offset)
            x, y = x * cos_offset - y * sin_offset, x * sin_offset + y * cos_offset

        self._rasterize(x, y)

    @staticmethod
    def _write_surface(surface, x, y, coverage, color):
        # Закрашиваем только пиксели частиц. В pixels3d первая ось — X.
        surface.fill(0)
        pixels = pygame.surfarray.pixels3d(surface)
        pixels[x, y] = coverage[:, None] * color
        del pixels

    def _rasterize(self, x, y):
        self.density.fill(0)

        px = (
            (x + 1)
            * 0.5
            * (self.size - 1)
        )

        py = (
            (y + 1)
            * 0.5
            * (self.size - 1)
        )

        floor_x = np.floor(px)
        floor_y = np.floor(py)
        ix = floor_x.astype(np.int32)
        iy = floor_y.astype(np.int32)
        fx = px - floor_x
        fy = py - floor_y
        xx = np.concatenate((ix, ix + 1, ix, ix + 1))
        yy = np.concatenate((iy, iy, iy + 1, iy + 1))
        weights = np.concatenate(((1 - fx) * (1 - fy), fx * (1 - fy), (1 - fx) * fy, fx * fy))
        np.clip(xx, 0, self.size - 1, out=xx)
        np.clip(yy, 0, self.size - 1, out=yy)
        np.maximum.at(self.density, (yy, xx), weights)
        coverage = np.sqrt(self.density[yy, xx])

        primary = self.color[:3]
        accent = self.color[3:]

        if np.max(self.color) < 1.0:
            self._write_surface(self.black_mask, xx, yy, coverage, 255)
            return

        self._write_surface(self.canvas, xx, yy, coverage, primary)
        # У белого кольца можно тонировать уже уменьшенную копию.
        white = np.all(primary == 255)
        if not white:
            self._write_surface(self.glow, xx, yy, coverage, accent)

        pygame.transform.smoothscale(
            self.canvas if white else self.glow,
            self.glow_small.get_size(),
            self.glow_small,
        )
        if white:
            self.glow_small.fill(tuple(map(int, accent)), special_flags=pygame.BLEND_RGB_MULT)

        # Свечение следует голосу, а при ожидании мягко проходит волной по кольцу.
        glow_level = min(255, int(190 + 45 * self.amp + 15 * self.waiting_motion
                                  * (1 + math.sin(self.time * 2))))
        self.glow_small.fill((glow_level,) * 3, special_flags=pygame.BLEND_RGB_MULT)

        pygame.transform.smoothscale(
            self.glow_small,
            self.glow.get_size(),
            self.glow,
        )

        if self._separate_glow > 0.5:
            self.canvas.blit(
                self.glow,
                (0, 0),
                special_flags=pygame.BLEND_RGB_MAX,
            )
        else:
            self.canvas.blit(
                self.glow,
                (0, 0),
                special_flags=pygame.BLEND_RGB_ADD,
            )

    def draw(self):
        with self._lock:
            inverted = self._inverted

        is_black = (
            float(np.max(self.color)) < 1.0
        )

        if is_black:
            self.black_canvas.fill(
                (255, 255, 255)
            )

            self.black_canvas.blit(
                self.black_mask,
                (0, 0),
                special_flags=pygame.BLEND_RGB_SUB,
            )

            source = self.black_canvas
        else:
            source = self.canvas

        if inverted:
            self.inverted_canvas.fill(
                (255, 255, 255)
            )

            self.inverted_canvas.blit(
                source,
                (0, 0),
                special_flags=pygame.BLEND_RGB_SUB,
            )

            source = self.inverted_canvas

        if self.window_size == self.size:
            self.screen.blit(
                source,
                (0, 0),
            )
        else:
            pygame.transform.smoothscale(
                source,
                self.output.get_size(),
                self.output,
            )

            self.screen.blit(
                self.output,
                (0, 0),
            )

        pygame.display.flip()

    def run(self, shortcuts_enabled=True):
        clock = pygame.time.Clock()

        self.running = True
        title_time = 0.0

        shortcuts = {
            pygame.K_1: "dubstep",
            pygame.K_2: "trap",
            pygame.K_3: "angelcore",
        }

        if shortcuts_enabled:
            print(
                "Управление:\n"
                "  Стрелки влево/вправо — смена цвета\n"
                "  1 — dubstep\n"
                "  2 — trap\n"
                "  3 — angelcore\n"
                "  I — инверсия\n"
                "  Пробел — демопульсация\n"
                "  L — режим прослушивания\n"
                "  T — запуск трека\n"
                "  Esc — выход"
            )

        try:
            while self.running:
                dt = min(
                    clock.tick(self.fps) / 1000,
                    0.1,
                )

                for event in pygame.event.get():
                    if event.type == pygame.QUIT:
                        self.running = False

                    elif event.type == pygame.KEYDOWN:
                        if event.key == pygame.K_ESCAPE:
                            self.running = False

                        elif not shortcuts_enabled:
                            continue

                        elif event.key == pygame.K_RIGHT:
                            self.cycle_color(1)

                        elif event.key == pygame.K_LEFT:
                            self.cycle_color(-1)

                        elif event.key == pygame.K_i:
                            self.set_inversion()

                        elif event.key == pygame.K_SPACE:
                            self.demo_mode = (
                                not self.demo_mode
                            )

                            print(
                                "Демопульсация:",
                                "вкл."
                                if self.demo_mode
                                else "выкл.",
                            )

                        elif event.key == pygame.K_l:
                            with self._lock:
                                self._listening = (
                                    not self._listening
                                )

                                listening = (
                                    self._listening
                                )

                            print(
                                "Прослушивание:",
                                "вкл."
                                if listening
                                else "выкл.",
                            )

                        elif event.key == pygame.K_t:
                            self._request_track()

                        elif event.key in shortcuts:
                            preset = (
                                shortcuts[event.key]
                            )

                            self.set_color(preset)

                            print(
                                f"Цвет: {preset}"
                            )

                if not self.running:
                    break

                self.update(dt)
                self.draw()

                title_time += dt

                if title_time >= 1:
                    with self._lock:
                        preset = self._preset
                        inverted = self._inverted

                    inversion_label = (
                        " | inverted"
                        if inverted
                        else ""
                    )

                    pygame.display.set_caption(
                        f"J.A.R.V.I.S. | "
                        f"{preset} | "
                        f"{clock.get_fps():.1f} FPS"
                        f"{inversion_label}"
                    )

                    title_time = 0.0

        finally:
            self.running = False
            pygame.display.quit()


if __name__ == "__main__":
    visualizer = NCSVisualizer(
        window_size=600,
        render_size=400,
        dot_count=100,
        fps=30,
    )

    visualizer.run()
