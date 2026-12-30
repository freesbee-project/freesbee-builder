"""Resolve a Config against the catalogs and render a Zephyr project."""
from __future__ import annotations

import json
import math
import re
import shutil
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import jinja2
import yaml

from .chip import Chip, ConfigError, DATA, Pin
from .config import ComponentCfg, Config, CustomAttr, CustomCluster
from .units import millis, seconds

ACCESS = {"R": "ACCESS_CONTROL_READ", "RW": "(ACCESS_CONTROL_READ | ACCESS_CONTROL_WRITE)",
          "RR": "(ACCESS_CONTROL_READ | ACCESS_CONTROL_REPORTABLE)",
          "RWR": "(ACCESS_CONTROL_READ | ACCESS_CONTROL_WRITE | ACCESS_CONTROL_REPORTABLE)"}
# user type -> (ZCL data type, C type, stdint type of the plugin API)
CUSTOM_TYPES = {
    "bool": ("BOOLEAN", "uint8_t", "bool"), "uint8": ("UINT8", "uint8_t", "uint8_t"),
    "uint16": ("UINT16", "uint16_t", "uint16_t"), "uint32": ("UINT32", "uint32_t", "uint32_t"),
    "int8": ("INT8", "int8_t", "int8_t"), "int16": ("INT16", "int16_t", "int16_t"),
    "int32": ("INT32", "int32_t", "int32_t"), "enum8": ("ENUM8", "uint8_t", "uint8_t"),
    "bitmap8": ("BITMAP8", "uint8_t", "uint8_t"), "bitmap16": ("BITMAP16", "uint16_t", "uint16_t"),
}
ZCL_CLUSTER_NUM_MAX_DEFAULT = 8
ZCL_ATTRIBUTE_NUM_MAX_DEFAULT = 16
COMMON_CLUSTERS = 2   # Basic, Identify on the first endpoint
GROUP_MAX = 4        # reported attributes of one cluster that go out in one command (the default)
GROUP_LIMIT = 8      # what one report frame holds


def load_catalog(kind: str) -> dict:
    out = {}
    for f in sorted((DATA / kind).glob("*.yaml")):
        out[f.stem] = yaml.safe_load(f.read_text())
    return out


def ident(s: str) -> str:
    return re.sub(r"\W", "_", s)


@dataclass
class Binding:
    ep: int
    cluster: dict
    name: str
    attr: dict
    var: str
    comp: str
    chan: str
    div: int
    map: list | None = None     # [(datapoint value, attribute value)] of a channel that counts whole values


@dataclass
class Ctx:
    cfg: Config
    chip: Chip
    clusters: dict
    pins_used: list[Pin] = field(default_factory=list)
    kconfig: list[str] = field(default_factory=list)
    overlay: list[str] = field(default_factory=list)
    comps: dict = field(default_factory=dict)
    inputs: list[str] = field(default_factory=list)
    gpio: object = None
    ias: list[dict] = field(default_factory=list)
    onoffs: list[dict] = field(default_factory=list)
    leds: list[str] = field(default_factory=list)
    n_store: int = 0
    customs: list[dict] = field(default_factory=list)
    lights: list[dict] = field(default_factory=list)
    buttons: list[dict] = field(default_factory=list)   # gesture engines (zbr_button)
    needs_serial: bool = False
    uarts_used: dict = field(default_factory=dict)    # UART node -> the component on it
    pin_wake: bool = True       # a pin can end the chip's deep sleep (chip.yaml sleep: pin_wake)


def _props(c, spec) -> str:
    """Devicetree properties of a component's node from the type's props: and the component's own values."""
    props = ""
    for name, default in spec.get("props", {}).items():
        v = c.model_extra.get(name, default)
        if v is True:
            props += f"\t\t{name};\n"
        elif isinstance(v, str):
            props += f"\t\t{name} = \"{v}\";\n"
        elif isinstance(v, int) and not isinstance(v, bool):
            props += f"\t\t{name} = <{v}>;\n"
        elif v is not False:
            raise ConfigError(f"component '{c.id}': {name}: {v!r} is a number, a string or true")
    return props


def _background(c, spec) -> bool:
    """A slow sensor is read on the system work queue, not in the Zigbee thread (a sleepy device reads it in place)."""
    v = c.model_extra.get("background", spec.get("background", False))
    if not isinstance(v, bool):
        raise ConfigError(f"component '{c.id}': background: is true or false")
    return v


def _chan_names(spec) -> dict:
    """Zephyr channels of a sensor type: SENSOR_CHAN_<name>, or a full name (IOTDRV_SENSOR_CHAN_...)."""
    return {n: (z if z.startswith("IOTDRV_") else f"SENSOR_CHAN_{z}") for n, z in
            (spec.get("channels") or {"temperature": "AMBIENT_TEMP", "humidity": "HUMIDITY"}).items()}


def _kind_sensor_i2c(ctx: Ctx, c, spec, bus_label):
    if bus_label is None:
        raise ConfigError(f"component '{c.id}': needs an i2c: bus")
    addr = c.model_extra.get("address", spec["address"])
    label = f"c_{ident(c.id)}"
    compat = spec["compatible"] if isinstance(spec["compatible"], list) else [spec["compatible"]]
    props = _props(c, spec)
    node = (f"\t{label}: {ident(c.id)}@{addr:x} {{\n\t\tcompatible = {', '.join(chr(34) + k + chr(34) for k in compat)};\n"
            f"\t\treg = <0x{addr:x}>;\n{props}\t}};\n")
    chans = _chan_names(spec)
    ctx.comps[c.id] = {
        "id": ident(c.id), "kind": "sensor_i2c", "label": label, "dt_node": node, "bus": bus_label,
        "chans": chans, "background": _background(c, spec), "includes": ["<zephyr/drivers/sensor.h>"],
    }
    ctx.kconfig += ["CONFIG_SENSOR=y", "CONFIG_I2C=y"]


def _kind_battery_adc(ctx: Ctx, c, spec, bus_label):
    if "battery_adc" not in ctx.chip.d:
        raise ConfigError(f"chip {ctx.chip.name} has no battery ADC description")
    empty = int(c.model_extra.get("empty_mv", 2200))
    full = int(c.model_extra.get("full_mv", 3000))
    ctx.comps[c.id] = {
        "id": ident(c.id), "kind": "battery_adc", "empty_mv": empty, "full_mv": full,
        "raw_to_mv": bool(ctx.chip.d["battery_adc"].get("raw_to_mv")),
        "chans": {"voltage": None, "percent": None}, "includes": ["<zephyr/drivers/adc.h>"],
    }
    ctx.kconfig += ["CONFIG_ADC=y"]
    ctx.overlay.append((ctx.chip.dir / ctx.chip.d["battery_adc"]["template"]).read_text())


def _ms(cid: str, key: str, value, lo: int, hi: int) -> int:
    """A duration option of a component, in milliseconds, between lo and hi."""
    try:
        ms = millis(value)
    except ValueError:
        raise ConfigError(f"component '{cid}': {key}: {value!r} is not a duration (500ms, 4s)")
    if not lo <= ms <= hi:
        raise ConfigError(f"component '{cid}': {key}: {value!r} is out of {lo} ms .. {hi} ms")
    return ms


def _kind_binary_input(ctx: Ctx, c, spec, bus_label):
    ref = c.model_extra.get("pin")
    if ref is None:
        raise ConfigError(f"component '{c.id}': pin: is required")
    p, pc = ctx.gpio(ref)
    label = f"in_{ident(c.id)}"
    flags = ["GPIO_ACTIVE_LOW" if pc.inverted else "GPIO_ACTIVE_HIGH"]
    if pc.pull == "up":
        flags.append("GPIO_PULL_UP")
    elif pc.pull == "down":
        flags.append("GPIO_PULL_DOWN")
    ctx.inputs.append(
        f"\t\t{label}: {label} {{\n\t\t\tgpios = <&{p.node} {p.num} ({' | '.join(flags)})>;\n"
        f"\t\t\tlabel = \"{c.id}\";\n\t\t}};\n")
    deb = millis(c.model_extra.get("debounce", "50ms"))
    release = _ms(c.id, "release_delay", c.model_extra.get("release_delay", 0), 0, 65535)
    ctx.comps[c.id] = {
        "id": ident(c.id), "kind": "binary_input", "label": label, "debounce": deb, "release": release,
        "wake": bool(c.model_extra.get("wake", ctx.pin_wake)), "chans": {"active": None}, "includes": [],
        "users": [],   # (callback statements), filled by the clusters that use it
        "initial": 2, "service": False, "poll": bool(c.model_extra.get("poll", False)),
    }


def _toggle_input(ctx: Ctx, cid: str, opts: dict):
    """toggle_input: an input; toggle_on_button: the service button's pin (button:)."""
    if opts.get("toggle_on_button"):
        if not ctx.cfg.button:
            raise ConfigError(f"component '{cid}': toggle_on_button needs button: (the pin of the button)")
        return "svc_button"
    return opts.get("toggle_input")


def _kind_relay(ctx: Ctx, c, spec, bus_label):
    ref = c.model_extra.get("pin")
    if ref is None:
        raise ConfigError(f"component '{c.id}': pin: is required")
    p, pc = ctx.gpio(ref)
    label = f"relay_{ident(c.id)}"
    pol = "GPIO_ACTIVE_LOW" if pc.inverted else "GPIO_ACTIVE_HIGH"
    ctx.leds.append(f"\t\t{label}: {label} {{\n\t\t\tgpios = <&{p.node} {p.num} {pol}>;\n"
                    f"\t\t\tlabel = \"{c.id}\";\n\t\t}};\n")
    led = c.model_extra.get("status_led", "none")
    led = "none" if led is False else led
    if led not in ("none", "same", "opposite"):
        raise ConfigError(f"component '{c.id}': status_led must be none, same or opposite")
    pulse = _ms(c.id, "pulse", c.model_extra.get("pulse", 0), 0, 65535)
    if "pulse" in c.model_extra and pulse < 10:
        raise ConfigError(f"component '{c.id}': pulse: {c.model_extra['pulse']!r} is shorter than 10 ms")
    ctx.comps[c.id] = {
        "id": ident(c.id), "kind": "relay", "label": label, "led": led, "chans": {}, "pulse": pulse,
        "toggle_input": _toggle_input(ctx, c.id, c.model_extra), "includes": [], "users": [],
    }


def _ratio(cid, key, value) -> Fraction:
    """A scale as an exact fraction: from 110/861 or from a number (to 6 digits)."""
    try:
        r = Fraction(str(value)) if isinstance(value, str) else Fraction(float(value))
        r = r.limit_denominator(1_000_000)
    except (ValueError, ZeroDivisionError):
        raise ConfigError(f"component '{cid}': {key}: '{value}' is not a number or a fraction like 110/861")
    if r <= 0:
        raise ConfigError(f"component '{cid}': {key} must be positive")
    return r


def _kind_energy_meter(ctx: Ctx, c, spec, bus_label):
    props, lines = {}, []
    for pname in spec["pins"]:
        ref = c.model_extra.get(pname)
        if ref is None:
            raise ConfigError(f"component '{c.id}': {pname}: (a pin) is required for {c.type}")
        p, _ = ctx.gpio(ref)
        lines.append(f"\t\t{pname}-gpios = <&{p.node} {p.num} GPIO_ACTIVE_HIGH>;\n")
    power_scale = c.model_extra.get("power_w_per_hz")
    for k, v in spec["props"].items():
        value = c.model_extra.get(k, v["default"])
        if k == "cf_pulses_per_kwh" and k not in c.model_extra and power_scale is not None:
            # one pulse is power_w_per_hz watt-seconds, whatever the datasheet's pulses per kWh
            value = round(3_600_000 / _ratio(c.id, "power_w_per_hz", power_scale))
        lines.append(f"\t\t{v['dt']} = <{int(value)}>;\n")
    for k, v in spec.get("scales", {}).items():
        if k in c.model_extra:
            r = _ratio(c.id, k, c.model_extra[k])
            lines.append(f"\t\t{v['dt']} = <{r.numerator} {r.denominator}>;\n")
    for k, v in spec["flags"].items():
        if c.model_extra.get(k, v["default"]):
            lines.append(f"\t\t{v['dt']};\n")
    label = f"c_{ident(c.id)}"
    ctx.overlay.append(f"/ {{\n\t{label}: {ident(c.id)} {{\n\t\tcompatible = \"{spec['compatible']}\";\n"
                       + "".join(lines) + "\t};\n};\n")
    ctx.n_store += 1
    ctx.comps[c.id] = {
        "id": ident(c.id), "kind": "energy_meter", "label": label,
        "chans": {"voltage": None, "current": None, "power": None, "energy": None},
        "includes": ["<zephyr/drivers/sensor.h>", "<iot_drivers/energy_meter.h>"],
        "store_item": 0xA0 + ctx.n_store - 1,
        "persist_step_wh": int(c.model_extra.get("persist_step_wh", 100)),
    }
    ctx.kconfig += ["CONFIG_SENSOR=y"]


def _uart_setup(ctx: Ctx, c, default_baud: int) -> dict:
    """Pins and the overlay of one of the chip's UARTs for a component's `uart: {tx, rx, baud, port}`; returns the
    UART's description. chip.yaml `uart:` is one description or a list of them (each has `node`, tx/rx pins and
    a template, tx/rx `any` for any pin, `console: true` when a debug build logs on it); `port:` names the node, else the first one
    no other component uses."""
    uart = c.model_extra.get("uart")
    d = ctx.chip.d.get("uart")
    if d is None:
        raise ConfigError(f"component '{c.id}': chip {ctx.chip.name} has no UART description")
    ports = d if isinstance(d, list) else [d]
    if not isinstance(uart, dict) or "tx" not in uart or "rx" not in uart:
        raise ConfigError(f"component '{c.id}': uart: {{tx: <pin>, rx: <pin>, baud: {default_baud}}} is required")
    taken = ctx.uarts_used
    if "port" in uart:
        hw = next((p for p in ports if p["node"] == uart["port"]), None)
        if hw is None:
            raise ConfigError(f"component '{c.id}': chip {ctx.chip.name} has no UART '{uart['port']}', "
                              f"it has: {', '.join(p['node'] for p in ports)}")
        if hw["node"] in taken:
            raise ConfigError(f"component '{c.id}': {hw['node']} is taken by component '{taken[hw['node']]}'")
    else:
        free = [p for p in ports if p["node"] not in taken]
        if not free:
            raise ConfigError(f"component '{c.id}': every UART of {ctx.chip.name} is taken "
                              f"({', '.join(f'{n}: {o}' for n, o in taken.items())})")
        if ctx.cfg.zigbee.debug:           # the console UART is the last choice of a debug build
            free = sorted(free, key=lambda p: bool(p.get("console")))
        tx, rx = ctx.gpio(uart["tx"])[0], ctx.gpio(uart["rx"])[0]
        # the first free UART the two pins can serve; none: the error is about the first free one
        hw = next((p for p in free if all(p[r] == "any" or q.name in p[r] for r, q in (("tx", tx), ("rx", rx)))),
                  free[0])
    tx, rx = ctx.gpio(uart["tx"])[0], ctx.gpio(uart["rx"])[0]
    for role, p in (("tx", tx), ("rx", rx)):
        if hw[role] != "any" and p.name not in hw[role]:
            raise ConfigError(f"component '{c.id}': {p.name} cannot be the UART {role.upper()} of "
                              f"{ctx.chip.name} ({hw['node']}); {role.upper()} pins: {', '.join(hw[role])}")
    if hw.get("console") and ctx.cfg.zigbee.debug:
        raise ConfigError(f"component '{c.id}': {hw['node']} is the debug console of {ctx.chip.name}; "
                          f"with debug: false (the default) the console is off and the UART is free")
    taken[hw["node"]] = c.id
    baud = int(uart.get("baud", default_baud))
    ctx.overlay.append(jinja2.Template((ctx.chip.dir / hw["template"]).read_text()).render(
        node=hw["node"], tx=tx.name, rx=rx.name, tx_pin=tx, rx_pin=rx, baud=baud))
    return hw


def _kind_sensor_uart(ctx: Ctx, c, spec, bus_label):
    """A Zephyr sensor driver on the chip's UART: the sensor's node is a child of the UART node."""
    hw = _uart_setup(ctx, c, spec["baud"])
    label = f"c_{ident(c.id)}"
    ctx.overlay.append(f"&{hw['node']} {{\n\t{label}: {ident(c.id)} {{\n\t\tcompatible = \"{spec['compatible']}\";\n"
                       f"{_props(c, spec)}\t}};\n}};\n")
    ctx.comps[c.id] = {
        "id": ident(c.id), "kind": "sensor_uart", "label": label, "chans": _chan_names(spec),
        "background": _background(c, spec),
        "includes": ["<zephyr/drivers/sensor.h>"] + [f"<{h}>" for h in spec.get("includes", [])],
    }
    ctx.kconfig += ["CONFIG_SENSOR=y", "CONFIG_SERIAL=y"]
    ctx.needs_serial = True


def _gpio_flags(pc, extra: list[str]) -> str:
    """Flags of a one-wire data pin: the pin's own pull, a pull-up unless it says down, and the given ones."""
    flags = ["GPIO_ACTIVE_HIGH"] + extra
    flags.append("GPIO_PULL_DOWN" if pc.pull == "down" else "GPIO_PULL_UP")
    return " | ".join(flags)


def _kind_sensor_gpio(ctx: Ctx, c, spec, bus_label):
    """A Zephyr sensor on one GPIO (the DHT family: the node has a `dio-gpios`), or on a 1-Wire bus bit-banged on
    one GPIO (spec bus: w1: the sensor is the child of a zephyr,w1-gpio node)."""
    ref = c.model_extra.get("pin")
    if ref is None:
        raise ConfigError(f"component '{c.id}': pin: (the data pin) is required for {c.type}")
    p, pc = ctx.gpio(ref)
    label = f"c_{ident(c.id)}"
    props = _props(c, spec)
    if spec.get("bus") == "w1":
        node = (f"/ {{\n\tw1_{ident(c.id)}: w1_{ident(c.id)} {{\n\t\tcompatible = \"zephyr,w1-gpio\";\n"
                f"\t\tgpios = <&{p.node} {p.num} ({_gpio_flags(pc, ['GPIO_OPEN_DRAIN'])})>;\n"
                f"\t\t{label}: {ident(c.id)} {{\n\t\t\tcompatible = \"{spec['compatible']}\";\n"
                f"\t\t\tfamily-code = <0x{spec['family']:02x}>;\n{props.replace(chr(9) * 2, chr(9) * 3)}\t\t}};\n\t}};\n}};\n")
        kconf = ["CONFIG_W1=y", "CONFIG_W1_NET=y"]
    else:
        node = (f"/ {{\n\t{label}: {ident(c.id)} {{\n\t\tcompatible = \"{spec['compatible']}\";\n"
                f"\t\t{spec.get('pin_prop', 'dio-gpios')} = <&{p.node} {p.num} ({_gpio_flags(pc, [])})>;\n{props}\t}};\n}};\n")
        kconf = ["CONFIG_GPIO=y"]
    ctx.overlay.append(node)
    ctx.comps[c.id] = {
        "id": ident(c.id), "kind": "sensor_gpio", "label": label, "chans": _chan_names(spec),
        "background": _background(c, spec),
        "includes": ["<zephyr/drivers/sensor.h>"],
    }
    ctx.kconfig += ["CONFIG_SENSOR=y"] + kconf


def _kind_tuya_mcu(ctx: Ctx, c, spec, bus_label):
    """A host MCU on a UART that speaks the Tuya serial protocol: datapoints become channels."""
    x = c.model_extra
    hw = _uart_setup(ctx, c, 9600)
    dp_list, seen = [], {}
    for name, ch in (x.get("channels") or {}).items():
        if not isinstance(ch, dict) or "dp" not in ch:
            raise ConfigError(f"component '{c.id}': channel '{name}' needs dp:")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", str(name)):
            raise ConfigError(f"component '{c.id}': channel name '{name}' is lowercase letters, digits and _")
        dp = int(ch["dp"])
        if not 0 <= dp <= 255:
            raise ConfigError(f"component '{c.id}': channel '{name}': dp {dp} is not 0..255")
        if dp in seen:
            raise ConfigError(f"component '{c.id}': dp {dp} is on '{seen[dp]}' and '{name}'")
        seen[dp] = name
        typ = ch.get("type", "value")
        if typ not in DP_TYPES:
            raise ConfigError(f"component '{c.id}': channel '{name}': type '{typ}' is none of "
                              f"{', '.join(DP_TYPES)}")
        r = _ratio(c.id, f"{name}.per_count", ch.get("per_count", 1))
        g = math.gcd(1000 * r.numerator, r.denominator)       # the channel is in milli-units
        num, den = 1000 * r.numerator // g, r.denominator // g
        if num * den >= 2 ** 31:                              # the 32-bit conversion of the generated code
            raise ConfigError(f"component '{c.id}': channel '{name}': per_count {ch.get('per_count')} "
                              f"does not fit the 32-bit conversion")
        write = bool(ch.get("write", False))
        lo = hi = None
        if "range" in ch:
            rng = ch["range"]
            if not write:
                raise ConfigError(f"component '{c.id}': channel '{name}': range: limits what is written, "
                                  f"it needs write: true")
            if not isinstance(rng, list) or len(rng) != 2:
                raise ConfigError(f"component '{c.id}': channel '{name}': range: [min, max] is expected")
            a, b = (Fraction(str(v)) / r for v in rng)
            lo, hi = math.ceil(a), math.floor(b)
            if lo > hi:
                raise ConfigError(f"component '{c.id}': channel '{name}': range {rng} holds no value of the datapoint")
        dp_list.append({"name": name, "dp": dp, "type": DP_TYPES[typ], "num": num, "den": den, "write": write,
                        "lo": lo, "hi": hi})
    if not dp_list:
        raise ConfigError(f"component '{c.id}': channels: is empty")
    ctx.comps[c.id] = {
        "id": ident(c.id), "kind": "tuya_mcu", "uart_node": hw["node"], "dps": dp_list,
        "chans": {d["name"]: None for d in dp_list}, "chan_valid": True,
        "includes": ["<iot_drivers/tuya_mcu.h>", "<iot_drivers/tuya_uart.h>"],
    }
    ctx.kconfig += ["CONFIG_SERIAL=y", "CONFIG_IOTDRV_TUYA_MCU=y", "CONFIG_IOTDRV_TUYA_UART=y"]
    ctx.needs_serial = True


LIGHT_CHANNELS = ("red", "green", "blue", "warm", "cool")


def _kind_pwm_light(ctx: Ctx, c, spec, bus_label):
    if ctx.lights:
        raise ConfigError("one pwm_light per device")
    me = c.model_extra
    me = {("warm" if k == "white" else k): v for k, v in me.items()}
    pins = {ch: me[ch] for ch in LIGHT_CHANNELS if ch in me}
    if not pins:
        raise ConfigError(f"component '{c.id}': give at least one of red, green, blue, warm (or white), cool")
    if ("red" in pins or "green" in pins or "blue" in pins) and not all(k in pins for k in ("red", "green", "blue")):
        raise ConfigError(f"component '{c.id}': a colour lamp needs red, green and blue")
    if "cool" in pins and "warm" not in pins:
        raise ConfigError(f"component '{c.id}': cool needs warm too (a white lamp has just white or warm)")
    resolved = {ch: ctx.gpio(ref) for ch, ref in pins.items()}
    assign = ctx.chip.pwm_assign([p.name for p, _ in resolved.values()])
    chans = {}
    for ch, (p, pc) in resolved.items():
        chans[ch] = {"channel": assign[p.name.upper()], "inverted": pc.inverted or bool(me.get("inverted", False))}
    mir = me.get("mireds", [153, 370])
    if len(mir) != 2 or not 100 <= mir[0] < mir[1] <= 1000:
        raise ConfigError(f"component '{c.id}': mireds: [cool, warm], like [153, 370]")
    pwm = ctx.chip.d["pwm"]
    ctx.overlay.append(jinja2.Template((ctx.chip.dir / pwm["template"]).read_text()).render(
        pins=[{"pin": resolved[ch][0].name.upper(), "channel": chans[ch]["channel"],
               "port": resolved[ch][0].port, "num": resolved[ch][0].num} for ch in chans]))
    has_rgb, has_w = "red" in pins, "warm" in pins
    caps = 0
    if has_rgb:
        caps |= 0x0001 | 0x0008 | 0x0010
    elif "cool" in pins:
        caps |= 0x0010
    ctx.n_store += 1
    comp = {
        "id": ident(c.id), "kind": "pwm_light", "chans": {}, "includes": [], "users": [],
        "pwm_node": pwm["device"], "period": pwm["period_cycles"], "channels": chans,
        "transition_ms": millis(me.get("transition", "300ms")), "mired_min": mir[0], "mired_max": mir[1],
        "store_item": 0xA0 + ctx.n_store - 1, "caps": caps, "has_rgb": has_rgb, "has_ct": "cool" in pins,
        "color_mode": 2 if (has_w and "cool" in pins) else 0, "mireds": min(max(370, mir[0]), mir[1]),
        "ep": None, "toggle_input": _toggle_input(ctx, c.id, me),
    }
    ctx.kconfig += ["CONFIG_PWM=y"]
    ctx.comps[c.id] = comp
    ctx.lights.append(comp)


KINDS = {"pwm_light": _kind_pwm_light, "sensor_i2c": _kind_sensor_i2c, "battery_adc": _kind_battery_adc,
         "binary_input": _kind_binary_input, "relay": _kind_relay,
         "energy_meter": _kind_energy_meter, "tuya_mcu": _kind_tuya_mcu, "sensor_uart": _kind_sensor_uart,
         "sensor_gpio": _kind_sensor_gpio}
DP_TYPES = {"value": "IOTDRV_TUYA_DP_VALUE", "bool": "IOTDRV_TUYA_DP_BOOL", "enum": "IOTDRV_TUYA_DP_ENUM"}


def _type_specs() -> dict:
    specs = {}
    for f in sorted((DATA / "components").glob("*.yaml")):
        specs.update(yaml.safe_load(f.read_text()))
    specs["battery_adc"] = {"kind": "battery_adc"}
    specs["binary_input"] = {"kind": "binary_input"}
    specs["relay"] = {"kind": "relay"}
    specs["pwm_light"] = {"kind": "pwm_light"}
    specs["tuya_mcu"] = {"kind": "tuya_mcu"}
    return specs


def resolve(cfg: Config):
    z = cfg.zigbee
    chip = Chip(z.chip)
    clusters = load_catalog("clusters")
    devices = yaml.safe_load((DATA / "devices.yaml").read_text())
    ctx = Ctx(cfg, chip, clusters)
    ctx.pin_wake = bool((chip.d.get("sleep") or {}).get("pin_wake", True))

    if z.role not in chip.d["roles"]:
        raise ConfigError(f"chip {chip.name} does not support role {z.role}")
    sleep = chip.d.get("sleep") or {}
    can_sleep = chip.d.get("sleep") is not None
    if sleep.get("mode", "deep") not in {"deep", "system_on", "deep_system_on"}:
        raise ConfigError(f"chip {chip.name}: unsupported sleep mode '{sleep.get('mode')}'")
    sleepy = (z.role == "end_device" and can_sleep) if z.sleepy is None else z.sleepy
    if sleepy and z.role != "end_device":
        raise ConfigError("sleepy: true needs role: end_device")
    if sleepy and not can_sleep:
        raise ConfigError(f"sleepy: true is not supported on {chip.name}: the chip pack describes no SED sleep "
                          f"for it (no sleep: in its chip.yaml). Use sleepy: false (the end device stays awake) "
                          f"or a router")
    power = z.power or ("battery" if z.role == "end_device" else "mains")
    poll_interval = z.poll_interval
    if sleepy and "poll_interval" not in z.model_fields_set:
        poll_interval = int(sleep.get("poll_interval", poll_interval))

    if z.role == "end_device" and not 1 <= poll_interval <= 60:
        raise ConfigError(f"poll_interval {poll_interval}s: the stack polls its parent every 1..60 s "
                          f"(CONFIG_ZIGBEE_ED_POLL_INTERVAL_MS); reports go out by their own min/max intervals")

    # --- pins
    named = {}
    for ref, v in cfg.pins.items():
        pc = cfg.pin_cfg(ref)
        named[ref] = (chip.pin(pc.pin), pc)
    seen = {}
    for ref, (p, _) in named.items():
        if p.name in seen:
            raise ConfigError(f"pin {p.name} used twice: '{seen[p.name]}' and '{ref}'")
        seen[p.name] = ref
        ctx.pins_used.append(p)

    def gpio(ref: str):
        if ref not in named:
            raise ConfigError(f"unknown pin '{ref}'; declare it under pins:")
        return named[ref]

    ctx.gpio = gpio

    # --- i2c buses
    buses = cfg.i2c if isinstance(cfg.i2c, list) else ([cfg.i2c] if cfg.i2c else [])
    bus_labels = {}
    bus_nodes = {}
    bus_devices = {}
    for b in buses:
        sda, scl = gpio(b.sda)[0], gpio(b.scl)[0]
        hw = chip.i2c_hw_for(sda.name, scl.name) if b.hw in ("auto", True) else None
        if b.hw is True and hw is None:
            raise ConfigError(f"i2c '{b.id}': {sda.name}/{scl.name} is not a hardware I2C pair on {chip.name}")
        if hw:
            device = hw.get("device", "i2c0")
            tpl = (chip.dir / hw["template"]).read_text()
            ctx.overlay.append(jinja2.Template(tpl).render(
                device=device, sda=sda.name, scl=scl.name, sda_pin=sda, scl_pin=scl))
            bus_labels[b.id] = f"&{device}"
            bus_devices[b.id] = device
        else:
            bus_nodes[b.id] = (f"i2c_{ident(b.id)}", sda, scl)
            bus_labels[b.id] = "soft"

    # --- components
    specs = _type_specs()
    comp_nodes: dict[str, list[str]] = {}
    for c in cfg.components:
        spec = specs.get(c.type)
        if spec is None:
            raise ConfigError(f"component '{c.id}': unknown type '{c.type}', known: {', '.join(sorted(specs))}")
        bus_id = c.model_extra.get("i2c", "default")
        if spec["kind"] == "sensor_i2c" and bus_id not in bus_labels:
            raise ConfigError(f"component '{c.id}': i2c bus '{bus_id}' not defined")
        KINDS[spec["kind"]](ctx, c, spec, bus_labels.get(bus_id) if spec["kind"] == "sensor_i2c" else None)
        if spec["kind"] == "sensor_i2c":
            ctx.comps[c.id]["bus_id"] = bus_id
            comp_nodes.setdefault(bus_id, []).append(ctx.comps[c.id]["dt_node"])

    # --- service inputs: the buttons whose long press joins and resets
    if cfg.button:
        _kind_binary_input(ctx, ComponentCfg(id="svc_button", type="binary_input", pin=cfg.button), None, None)
    svc = cfg.service
    service_ids = []
    if svc and svc.inputs == "any":
        service_ids = [i for i, c in ctx.comps.items() if c["kind"] == "binary_input"]
        if not service_ids:
            raise ConfigError("service: inputs: any, but the device has no binary_input component")
    elif svc:
        for i in svc.inputs:
            comp = ctx.comps.get(i)
            if comp is None or comp["kind"] != "binary_input":
                raise ConfigError(f"service: inputs: '{i}' is not a binary_input component")
            service_ids.append(i)
    if cfg.button:
        service_ids = list(dict.fromkeys(["svc_button", *service_ids]))
    for i in service_ids:
        comp = ctx.comps[i]
        if sleepy and ctx.pin_wake and not comp["wake"]:
            raise ConfigError(f"service input '{i}': a sleepy device needs wake: true on it")
        comp["service"] = True
    service = {"hold_ms": (svc.hold if svc else 5) * 1000, "search_ms": (svc.search_time if svc else 60) * 1000,
               "inputs": service_ids, "on_boot": not service_ids,
               "on_power_on": bool(service_ids) and (svc.search_on_power_on if svc else True)}
    if not service_ids:
        service["search_ms"] = 0              # no button: the search stays open until the device joins

    # i2c bus nodes: hw bus gets children under &i2c0, soft bus is a gpio-i2c node
    overlay_tail = []
    for b in buses:
        kids = "".join(comp_nodes.get(b.id, []))
        if b.id not in bus_nodes:
            overlay_tail.append(f"&{bus_devices[b.id]} {{\n{kids}}};\n")
        else:
            label, sda, scl = bus_nodes[b.id]
            overlay_tail.append(
                f"/ {{\n\t{label}: i2c {{\n\t\tcompatible = \"gpio-i2c\";\n"
                f"\t\tclock-frequency = <I2C_BITRATE_STANDARD>;\n"
                f"\t\tsda-gpios = <&{sda.node} {sda.num} GPIO_PULL_UP>;\n"
                f"\t\tscl-gpios = <&{scl.node} {scl.num} GPIO_PULL_UP>;\n"
                f"\t\t#address-cells = <1>;\n\t\t#size-cells = <0>;\n\n{kids}\t}};\n}};\n")

    if ctx.leds:
        overlay_tail.append("/ {\n\tleds {\n\t\tcompatible = \"gpio-leds\";\n" + "".join(ctx.leds) + "\t};\n};\n")
    if ctx.inputs:
        overlay_tail.append("/ {\n\tzbr_inputs {\n\t\tcompatible = \"gpio-keys\";\n" + "".join(ctx.inputs) + "\t};\n};\n")

    # led
    if cfg.status_led:
        p, pc = gpio(cfg.status_led)
        pol = "GPIO_ACTIVE_LOW" if pc.inverted else "GPIO_ACTIVE_HIGH"
        if chip.d.get("led0_node", True):
            overlay_tail.append(f"&led0 {{\n\tgpios = <&{p.node} {p.num} {pol}>;\n}};\n")
        else:   # the board has no led0: make it
            overlay_tail.append(
                f"/ {{\n\taliases {{ led0 = &status_led; }};\n\tleds {{\n\t\tcompatible = \"gpio-leds\";\n"
                f"\t\tstatus_led: status_led {{\n\t\t\tgpios = <&{p.node} {p.num} {pol}>;\n"
                f"\t\t\tlabel = \"Status\";\n\t\t}};\n\t}};\n}};\n")

    if sleepy and not ctx.pin_wake:
        # the pins cannot end this chip's sleep: an input is seen only while it is awake. The service button is
        # fine (the device does not sleep until it has joined), a sensor input would miss what happens asleep.
        for i, c in ctx.comps.items():
            if c["kind"] == "binary_input" and i != "svc_button":
                raise ConfigError(f"component '{i}': {chip.name} has no pin wake from its deep sleep, a sleepy "
                                  f"device would miss what the input does while it sleeps. Use sensors read "
                                  f"on a timer, or sleepy: false")

    # --- endpoints
    eps, bindings, writes = [], [], []
    for ei, e in enumerate(cfg.endpoints):
        if e.device not in devices:
            raise ConfigError(f"endpoint {e.id}: unknown device '{e.device}', known: {', '.join(devices)}")
        ep = {"id": e.id, "dev_id": devices[e.device], "dev_ver": e.version, "clusters": [],
              "first": ei == 0, "out": [], "switch": False}
        for cname, ccfg in e.clusters.items():
            ccfg = dict(ccfg or {})
            cat = clusters.get(cname)
            custom = next((c for c in cfg.custom_clusters if c.name == cname), None)
            if cat is None and custom is not None:
                _custom(ctx, e, ep, ccfg, custom, sleepy)
                continue
            if cat is None:
                raise ConfigError(f"endpoint {e.id}: unknown cluster '{cname}', known: {', '.join(clusters)}")
            ctx.kconfig += [k for k in cat.get("kconfig", [])]
            cl = {"name": cname, "cat": cat, "attrs": [], "var": f"ep{e.id}_{cname}", "ias": None, "onoff": None, "custom": None, "light": None, "light_kind": None}
            if cat.get("special") == "ias_zone":
                _ias(ctx, e, cl, ccfg, cat, sleepy)
                ep["clusters"].append(cl)
                continue
            if cat.get("special") in ("light_level", "light_color"):
                _light_cluster(ctx, e, cl, ccfg, cat)
                ep["clusters"].append(cl)
                continue
            if cat.get("special") == "on_off_switch":
                ctx.kconfig += cat.get("kconfig", [])
                _switch(ctx, e, ep, ccfg, cat, sleepy)
                continue
            if cat.get("special") == "on_off":
                _onoff(ctx, e, cl, ccfg, cat)
                ep["clusters"].append(cl)
                continue
            extras, ccfg = _extras(cname, ccfg, e.id)
            if extras:
                cat = {**cat, "attributes": {**cat["attributes"], **extras}}
            srcs, owners = _bindings_of(cname, cat, ccfg, e.id)
            for aname, a in cat["attributes"].items():
                if aname in owners:                       # multiplier / divisor of a measured attribute
                    owner, value = owners[aname]
                    if srcs[owner][0] is None:            # the value is not bound: no pair either
                        continue
                    a = {**a, "const": value}
                elif "pair" in a:
                    mult, dvs = _pair_of(cat, a, srcs[aname][1], cname, aname)
                    a = {**a, "scale": mult / dvs, "pair_vals": (mult, dvs)}
                elif a.get("extra") or ("scale" in a and ("multiplier" in srcs[aname][1]
                                                          or "divisor" in srcs[aname][1])):
                    # an attribute of the device, or a step of the binding's own: multiplier / divisor
                    mult, dvs = _step_of(cname, aname, srcs[aname][1])
                    a = {**a, "scale": mult / dvs, "pair_vals": (mult, dvs)}
                elif "scale" in ccfg and aname == _first_measured(cat):
                    a = {**a, "scale": float(ccfg["scale"])}
                v = f"{cl['var']}_{aname}"
                at = {"name": aname, "a": a, "var": v, "access": ACCESS[a["access"]]}
                if "const" in a:
                    at["const"] = a["const"]
                    cl["attrs"].append(at)
                    continue
                src = srcs[aname][0]
                if src is None:
                    cl["attrs"].append({**at, "init": a.get("invalid", 0), "unbound": True})
                    continue
                comp, _, chan = str(src).partition(".")
                chan = chan or a["channel"]
                if comp not in ctx.comps:
                    raise ConfigError(f"endpoint {e.id}/{cname}: source '{src}': no component '{comp}'")
                if chan not in ctx.comps[comp]["chans"]:
                    raise ConfigError(f"endpoint {e.id}/{cname}: component '{comp}' has no channel '{chan}'"
                                      f" (has: {', '.join(ctx.comps[comp]['chans'])})")
                if "pair_vals" in a:        # the channel is in milli-units: the step must be a whole number of them
                    mult, dvs = a["pair_vals"]
                    if (1000 * mult) % dvs:
                        raise ConfigError(f"endpoint {e.id}/{cname}.{aname}: multiplier/divisor {mult}/{dvs} is "
                                          f"finer than the channel unit (a multiple of 1/1000 is needed)")
                    div = 1000 * mult // dvs
                else:
                    div = round(a["scale"] * 1000)
                if div < 1:
                    raise ConfigError(f"{cname}.{aname}: scale {a['scale']} is finer than the channel unit")
                at.update(init=a.get("invalid", 0), comp=comp, chan=chan, div=div)
                bmap, wr = _write_and_map(ctx, e.id, cname, aname, a, comp, chan, srcs[aname][1], at)
                if wr:
                    writes.append(_write_of(e.id, cat, a, comp, chan, div, ctx.comps[comp], bmap))
                if a.get("event"):
                    if ctx.comps[comp]["kind"] != "binary_input":
                        raise ConfigError(f"endpoint {e.id}/{cname}: source '{src}' is not a binary_input component")
                    ctx.comps[comp]["initial"] = 0
                    ctx.comps[comp]["users"].append(
                        f"if ({v} != (uint8_t)active) {{ {v} = active; zcl_setAttrVal({e.id}, {cat['id']}, "
                        f"{a['id']}, (uint8_t *)&{v}); " + ("zb_schedule_report(); " if sleepy else "") + "}")
                # reporting defaults, user override in physical units
                rep = dict(a.get("report", {}))
                rep.update(ccfg.get("report", {}) if aname == _first_measured(cat) else {})
                rep.update(srcs[aname][1].get("report", {}))
                if "report" in a or rep:
                    r = {
                        "min": seconds(rep["min"]), "max": seconds(rep["max"]),
                        "change": round(float(rep.get("change", 0)) / a["scale"]),
                    }
                    at["report"] = r
                cl["attrs"].append(at)
                if not a.get("event"):
                    bindings.append(Binding(e.id, cl, aname, at, v, comp, chan, div, bmap))
            ep["clusters"].append(cl)
        eps.append(ep)

    # the stack's cluster table is one for all endpoints; Basic and Identify count once
    n_total = COMMON_CLUSTERS + sum(len(ep["clusters"]) for ep in eps)
    ctx_cluster_max = max(ZCL_CLUSTER_NUM_MAX_DEFAULT, n_total)
    max_attrs = max((len(c["attrs"]) + 1 for ep in eps for c in ep["clusters"]), default=0)

    # ordered report items: per endpoint, per cluster (adjacent)
    items = []
    for ep in eps:
        for cl in ep["clusters"]:
            for at in cl["attrs"]:
                if "report" in at and sleepy and "invalid" in at["a"] and at["a"]["c_type"] != "uint64_t":
                    items.append((ep["id"], cl, at))
    defaults = [(ep["id"], cl, at) for ep in eps for cl in ep["clusters"] for at in cl["attrs"] if "report" in at]
    # ota file / report group limits
    group_max = GROUP_MAX
    for ep in eps:
        for cl in ep["clusters"]:
            n_rep = sum(1 for a in cl["attrs"] if "report" in a)
            if n_rep > GROUP_LIMIT:
                raise ConfigError(f"cluster {cl['name']}: more than {GROUP_LIMIT} reported attributes")
            group_max = max(group_max, n_rep)

    return {
        "cfg": cfg, "chip": chip, "sleepy": sleepy, "power": power, "poll_interval": poll_interval,
        "eps": eps, "ctx": ctx,
        "bindings": bindings, "writes": writes, "defaults": defaults, "inputs": ctx.inputs, "inputs_used": bool(ctx.inputs), "onoffs": ctx.onoffs, "lights": ctx.lights, "service": service, "customs": ctx.customs, "switches": any(ep["switch"] for ep in eps), "buttons": ctx.buttons, "ias": ctx.ias, "items": items, "cluster_max": ctx_cluster_max, "group_max": group_max,
        "attr_max": max(ZCL_ATTRIBUTE_NUM_MAX_DEFAULT, max_attrs), "overlay_tail": overlay_tail,
        "ports": chip.ports(ctx.pins_used),
    }


def _word(v):
    """YAML 1.1 reads a bare on/off as a boolean: give the word back."""
    return {True: "on", False: "off"}.get(v, v) if isinstance(v, bool) else v


def _custom(ctx: Ctx, e, ep, ccfg, cc, sleepy):
    if any(c["name"] == cc.name for c in ctx.customs):
        raise ConfigError(f"custom cluster '{cc.name}' is used on two endpoints; one instance per device")
    if ccfg:
        raise ConfigError(f"endpoint {e.id}/{cc.name}: a custom cluster takes no options here")
    var = f"ep{e.id}_{cc.name}"
    cat = {"id": f"0x{cc.id:04X}", "header": None, "register": f"{var}_register", "kconfig": []}
    cl = {"name": cc.name, "cat": cat, "attrs": [], "var": var, "ias": None, "onoff": None, "custom": None, "light": None, "light_kind": None}
    persisted, size = [], 0
    ids = set()
    for a in cc.attributes:
        if a.id in ids:
            raise ConfigError(f"custom cluster {cc.name}: attribute id 0x{a.id:04X} twice")
        ids.add(a.id)
        zt, ct, api = CUSTOM_TYPES[a.type]
        reportable = a.report is not None
        acc = ("RW" if a.access == "rw" else "R") + ("R" if reportable and a.access == "rw" else "")
        if reportable and a.access == "r":
            acc = "RR"
        ad = {"id": f"0x{a.id:04X}", "type": zt, "c_type": ct}
        if a.invalid is not None:
            ad["invalid"] = a.invalid
        at = {"name": a.name, "a": ad, "var": f"{var}_{a.name}", "access": ACCESS[acc],
              "init": float(a.default) if a.type == "float" else int(a.default), "unbound": True,
              "api": api, "persist": a.persist, "ep": e.id, "cluster_id": cat["id"]}
        if reportable:
            r = a.report
            at["report"] = {"min": seconds(r.get("min", "10s")), "max": seconds(r.get("max", "5min")),
                            "change": int(r.get("change", 0))}
        if a.persist:
            size += {"uint8_t": 1, "int8_t": 1, "uint16_t": 2, "int16_t": 2, "uint32_t": 4, "int32_t": 4, "float": 4}[ct]
            persisted.append(at)
        cl["attrs"].append(at)
    if size > 32:
        raise ConfigError(f"custom cluster {cc.name}: persisted attributes take {size} bytes, at most 32")
    ctx.n_store += 1 if persisted else 0
    cl["custom"] = {"name": cc.name, "ep": e.id, "manu": cc.manufacturer_code, "id": cat["id"],
                    "commands": [(c.id, c.name) for c in cc.commands], "persisted": persisted,
                    "store_item": 0xA0 + ctx.n_store - 1, "attrs": cl["attrs"], "var": var}
    ctx.customs.append(cl["custom"])
    ep["clusters"].append(cl)


def _use_input(ctx, name, mode, who):
    comp = ctx.comps.get(name)
    if comp is None or comp["kind"] != "binary_input":
        raise ConfigError(f"{who}: '{name}' is not a binary_input component")
    comp["initial"] = min(comp["initial"], mode)
    return comp


BUTTON_MODES = ["toggle", "momentary", "multifunction", "level_up", "level_down", "scene", "clicks"]
GESTURES = ["single", "double", "triple", "hold"]
GESTURE_CMDS = ["none", "toggle", "on", "off", "brighter", "dimmer", "scene"]
_SWITCH_KEYS = {"source", "action", "release_action", "mode", "modes", "configurable", "scene", "window", "hold", "gestures"}


def _switch(ctx, e, ep, ccfg, cat, sleepy):
    who = f"endpoint {e.id}/on_off_switch"
    extra = set(ccfg) - _SWITCH_KEYS
    if extra:
        raise ConfigError(f"{who}: unknown keys {sorted(extra)}")
    smart = any(k in ccfg for k in ("mode", "modes", "configurable", "scene", "window", "hold", "gestures"))
    mode = ccfg.get("mode", "toggle")
    if mode not in BUTTON_MODES:
        raise ConfigError(f"{who}: mode must be one of {', '.join(BUTTON_MODES)}, got {mode!r}")
    act = _word(ccfg.get("action", "on" if mode == "momentary" else "toggle"))
    rel = _word(ccfg.get("release_action", "off" if mode == "momentary" and "action" not in ccfg else None))
    for a in (act, rel):
        if a is not None and a not in cat["actions"]:
            raise ConfigError(f"{who}: action must be one of {', '.join(cat['actions'])}, got {a!r}")
    comp = _use_input(ctx, ccfg.get("source"), 1, who)
    if sleepy and not comp["wake"]:
        raise ConfigError(f"{who}: a sleepy switch needs wake: true on '{ccfg['source']}'")
    if not smart:
        stmt = f"if (active) {{ zbr_switch_send({e.id}, {cat['actions'][act]}); }}"
        if rel:
            stmt = stmt[:-1] + f"}} else {{ zbr_switch_send({e.id}, {cat['actions'][rel]}); }}"
        comp["users"].append(stmt)
        ep["out"].append(cat["out_cluster"])
        ep["switch"] = True
        return
    _smart_switch(ctx, e, ep, ccfg, cat, comp, mode, act, rel, who)


def _gestures(who, raw, enabled):
    """gestures: {single: {send: toggle, group: 0x0101, scene: 1}, double: ..., triple: ..., hold: ...} as numbers"""
    raw = raw or {}
    if not isinstance(raw, dict) or set(raw) - set(GESTURES):
        raise ConfigError(f"{who}: gestures: is a map of {', '.join(GESTURES)}")
    if raw and not enabled:
        raise ConfigError(f"{who}: gestures: belongs to the mode clicks (add it to modes)")
    out = {}
    for g in GESTURES:
        d = raw.get(g) or {}
        if not isinstance(d, dict) or set(d) - {"send", "group", "scene"}:
            raise ConfigError(f"{who}: gestures.{g}: is {{send: toggle, group: 0x0101, scene: 1}}")
        send = _word(d.get("send", "none"))
        if send not in GESTURE_CMDS:
            raise ConfigError(f"{who}: gestures.{g}.send must be one of {', '.join(GESTURE_CMDS)}, got {send!r}")
        grp, sc = int(d.get("group", 0)), int(d.get("scene", 1))
        if not 0 <= grp <= 0xFFF7 or not 0 <= sc <= 255:
            raise ConfigError(f"{who}: gestures.{g}: group is 0..0xFFF7, scene 0..255")
        out[g] = {"cmd": GESTURE_CMDS.index(send), "group": grp, "scene": sc}
    return out


def _gesture_attrs(gest, enabled):
    """Settings of the gestures in the cluster: command, group and scene each (0xF010 + 4 per gesture)."""
    if not enabled:
        return []
    out = []
    for i, g in enumerate(GESTURES):
        base = 0xF010 + 4 * i
        out += [CustomAttr(id=base, name=f"{g}_cmd", type="enum8", access="rw", persist=True, default=gest[g]["cmd"]),
                CustomAttr(id=base + 1, name=f"{g}_group", type="uint16", access="rw", persist=True,
                           default=gest[g]["group"]),
                CustomAttr(id=base + 2, name=f"{g}_scene", type="uint8", access="rw", persist=True,
                           default=gest[g]["scene"])]
    return out


def _smart_switch(ctx, e, ep, ccfg, cat, comp, mode, act, rel, who):
    """A button with the gesture engine: a fixed mode, or one the coordinator writes (configurable)."""
    configurable = bool(ccfg.get("configurable", False))
    modes = ccfg.get("modes", BUTTON_MODES if configurable else [mode])
    if not isinstance(modes, list) or not modes or any(m not in BUTTON_MODES for m in modes):
        raise ConfigError(f"{who}: modes: is a list of {', '.join(BUTTON_MODES)}")
    if mode not in modes:
        raise ConfigError(f"{who}: mode {mode!r} is not in modes {modes}")
    if "modes" in ccfg and not configurable and len(modes) > 1:
        raise ConfigError(f"{who}: several modes need configurable: true (the coordinator picks one)")
    scene = ccfg.get("scene", {})
    if not isinstance(scene, dict) or set(scene) - {"id", "group"}:
        raise ConfigError(f"{who}: scene: is {{id: 1, group: 0}}")
    sid, gid = int(scene.get("id", 1)), int(scene.get("group", 0))
    if not 0 <= sid <= 255 or not 0 <= gid <= 0xFFF7:
        raise ConfigError(f"{who}: scene id is 0..255, group 0..0xFFF7")
    window = _ms(f"{who}", "window", ccfg.get("window", "500ms"), 100, 2000)
    hold = _ms(f"{who}", "hold", ccfg.get("hold", "500ms"), 200, 5000)
    ix = {m: i for i, m in enumerate(BUTTON_MODES)}
    mask = sum(1 << ix[m] for m in modes)
    gest = _gestures(who, ccfg.get("gestures"), "clicks" in modes)
    if mode == "clicks" and not configurable and all(g["cmd"] == 0 for g in gest.values()):
        raise ConfigError(f"{who}: mode clicks needs gestures: (or configurable: true)")
    var = f"btn{e.id}"
    b = {"var": var, "ep": e.id, "action": cat["actions"][act], "release": cat["actions"][rel] if rel else "-1",
         "window": window, "hold": hold, "mask": mask, "default": ix[mode], "consts": [], "pv": "NULL"}
    if configurable:
        cc = CustomCluster(name=f"swcfg{e.id}", id=0x0007, attributes=[
            CustomAttr(id=0xF000, name="press_mode", type="enum8", access="rw", persist=True, default=ix[mode]),
            CustomAttr(id=0xF001, name="scene_id", type="uint8", access="rw", persist=True, default=sid),
            CustomAttr(id=0xF002, name="group_id", type="uint16", access="rw", persist=True, default=gid),
            *_gesture_attrs(gest, "clicks" in modes)])
        _custom(ctx, e, ep, {}, cc, False)
        pre = f"ep{e.id}_swcfg{e.id}"
        b.update(mode=f"&{pre}_press_mode", scene=f"&{pre}_scene_id", group=f"&{pre}_group_id")
        b["gest"] = [(f"&{pre}_{g}_cmd", f"&{pre}_{g}_group", f"&{pre}_{g}_scene") for g in GESTURES] \
            if "clicks" in modes else []
    else:
        b["consts"] = [f"static const uint8_t {var}_mode = {ix[mode]};",
                       f"static const uint8_t {var}_scene = {sid};",
                       f"static const uint16_t {var}_group = {gid};"]
        b.update(mode=f"&{var}_mode", scene=f"&{var}_scene", group=f"&{var}_group")
        b["gest"] = []
        if "clicks" in modes:
            for g in GESTURES:
                b["consts"] += [f"static const uint8_t {var}_{g}_cmd = {gest[g]['cmd']};",
                                f"static const uint16_t {var}_{g}_group = {gest[g]['group']};",
                                f"static const uint8_t {var}_{g}_scene = {gest[g]['scene']};"]
            b["gest"] = [(f"&{var}_{g}_cmd", f"&{var}_{g}_group", f"&{var}_{g}_scene") for g in GESTURES]
    if "multifunction" in modes:
        mc = CustomCluster(name=f"msi{e.id}", id=0x0012, attributes=[
            CustomAttr(id=0x0055, name="present_value", type="uint16", default=300),
            CustomAttr(id=0x004A, name="number_of_states", type="uint16", default=256),
            CustomAttr(id=0x0051, name="out_of_service", type="bool"),
            CustomAttr(id=0x006F, name="status_flags", type="bitmap8")])
        _custom(ctx, e, ep, {}, mc, False)
        b["pv"] = f"&ep{e.id}_msi{e.id}_present_value"
    outs = [cat["out_cluster"]]
    if {"level_up", "level_down"} & set(modes):
        outs.append("ZCL_CLUSTER_GEN_LEVEL_CONTROL")
        ctx.kconfig.append("CONFIG_ZIGBEE_ZCL_LEVEL_CTRL=y")
    if "clicks" in modes:
        outs += [o for o in ("ZCL_CLUSTER_GEN_LEVEL_CONTROL",) if o not in outs]
        ctx.kconfig.append("CONFIG_ZIGBEE_ZCL_LEVEL_CTRL=y")
    if {"scene", "clicks"} & set(modes):
        outs.append("ZCL_CLUSTER_GEN_SCENES")
        ctx.kconfig.append("CONFIG_ZIGBEE_ZCL_SCENE=y")
    ep["out"] += [o for o in outs if o not in ep["out"]]
    ctx.buttons.append(b)
    comp["users"].append(f"zbr_button_event(&{var}, active);")
    ep["switch"] = True


def _ias(ctx: Ctx, e, cl, ccfg, cat, sleepy):
    zt = ccfg.get("zone_type")
    if zt not in cat["zone_types"]:
        raise ConfigError(f"endpoint {e.id}/ias_zone: zone_type must be one of "
                          f"{', '.join(cat['zone_types'])}, got {zt!r}")
    if "source" in ccfg:
        ccfg.setdefault("alarm1", ccfg.pop("source"))
    extra = set(ccfg) - {"zone_type", *cat["bits"]}
    if extra:
        raise ConfigError(f"endpoint {e.id}/ias_zone: unknown keys {sorted(extra)}")
    if "alarm1" not in ccfg:
        raise ConfigError(f"endpoint {e.id}/ias_zone: alarm1 (or source) is required")
    idx = len(ctx.ias)
    z = {"var": f"ep{e.id}_ias", "ep": e.id, "zone_type": cat["zone_types"][zt], "slot": idx,
         "bits": []}
    for key, mask in cat["bits"].items():
        if key not in ccfg:
            continue
        comp = _use_input(ctx, ccfg[key], 0, f"endpoint {e.id}/ias_zone: {key}")
        comp["users"].append(f"zbr_ias_set(&{z['var']}, 0x{mask:04X}, active);")
        if sleepy and not comp["wake"]:
            raise ConfigError(f"component '{ccfg[key]}': a sleepy IAS sensor needs wake: true on its input")
        z["bits"].append((key, ccfg[key]))
    ctx.ias.append(z)
    cl["ias"] = z


def _light_ep(comp, ep_id):
    if comp["ep"] not in (None, ep_id):
        raise ConfigError(f"the light '{comp['id']}' is on endpoint {comp['ep']} and {ep_id}; "
                          f"its On/Off, Level and Color Control clusters belong to one endpoint")
    comp["ep"] = ep_id


def _light_cluster(ctx, e, cl, ccfg, cat):
    comp = ctx.comps.get(ccfg.get("source"))
    if comp is None or comp["kind"] != "pwm_light":
        raise ConfigError(f"endpoint {e.id}/{cl['name']}: source: '{ccfg.get('source')}' is not a pwm_light component")
    _light_ep(comp, e.id)
    if cat["special"] == "light_color" and not (comp["has_rgb"] or comp["has_ct"]):
        raise ConfigError(f"endpoint {e.id}/color_control: the light '{comp['id']}' has no RGB or warm+cool "
                          f"channels; a white lamp takes level only")
    cl["light"] = comp
    cl["light_kind"] = cat["special"]


def _onoff(ctx: Ctx, e, cl, ccfg, cat):
    comp = ctx.comps.get(ccfg.get("source"))
    if comp is None or comp["kind"] not in ("relay", "pwm_light"):
        raise ConfigError(f"endpoint {e.id}/on_off: source: '{ccfg.get('source')}' is not a relay or pwm_light component")
    if comp["kind"] == "pwm_light":
        _light_ep(comp, e.id)
    pulse = comp.get("pulse", 0)
    startup = _word(ccfg.get("startup", "off" if pulse else "previous"))
    if startup not in ("off", "on", "previous"):
        raise ConfigError(f"endpoint {e.id}/on_off: startup must be off, on or previous")
    if pulse and startup != "off":
        raise ConfigError(f"endpoint {e.id}/on_off: '{comp['id']}' is a pulse: it starts off, "
                          f"startup: {startup} makes no sense")
    ctx.n_store += 1
    o = {"var": f"ep{e.id}_onoff", "ep": e.id, "relay": comp, "startup": ("off", "on", "previous").index(startup),
         "item": 0xA0 + ctx.n_store - 1, "pulse": pulse,
         "report": {k: seconds(v) for k, v in cat["report"].items()}}
    comp["onoff_var"] = o["var"]
    ti = comp.get("toggle_input")
    if ti:
        inp = _use_input(ctx, ti, 2, f"component '{comp['id']}': toggle_input")
        inp["users"].append(f"if (active) {{ zbr_onoff_set(&{o['var']}, !{o['var']}.state); }}")
    ctx.onoffs.append(o)
    cl["onoff"] = o


def _bindings_of(cname, cat, ccfg, ep_id):
    """The source of every attribute of a cluster (with its options) and the multiplier/divisor
    attributes that belong to a measured one. An attribute is bound by "comp.chan" or by
    {source: comp.chan, multiplier: 1, divisor: 100}; the pair is read-only and added to the cluster only
    together with its bound value, so it is never bound on its own."""
    attrs = cat["attributes"]
    members = {}
    for an, a in attrs.items():
        for role, pn in (a.get("pair") or {}).items():
            members[pn] = an
    for pn in members:
        if ccfg.get(pn) is not None:
            raise ConfigError(f"endpoint {ep_id}/{cname}: '{pn}' is derived from {members[pn]}'s "
                              f"multiplier/divisor, it takes no source")
    srcs = {}
    for an, a in attrs.items():
        if "const" in a:
            continue
        bind, opts = ccfg.get(an), {}
        if isinstance(bind, dict):
            opts = dict(bind)
            bind = opts.pop("source", None)
        short = ccfg.get("source")
        if bind is None and short is not None and ("." not in str(short) or an == _first_measured(cat)):
            bind = short
        unknown = set(opts) - {"multiplier", "divisor", "report", "write", "map"}
        if unknown:
            raise ConfigError(f"endpoint {ep_id}/{cname}.{an}: unknown option {', '.join(sorted(unknown))} "
                              f"(source, write, map, multiplier, divisor, report)")
        if ("multiplier" in opts or "divisor" in opts) and "pair" not in a and not a.get("extra") \
                and "scale" not in a:
            raise ConfigError(f"endpoint {ep_id}/{cname}.{an}: it has no multiplier/divisor of its own")
        srcs[an] = (bind, opts)
    owners = {}
    for an, a in attrs.items():
        if "pair" in a:
            mult, dvs = _pair_of(cat, a, srcs[an][1], cname, an)
            owners[a["pair"]["multiplier"]] = (an, mult)
            owners[a["pair"]["divisor"]] = (an, dvs)
    return srcs, owners


def _step_of(cname, aname, opts):
    """multiplier and divisor of an attribute of the device (the default is 1/1)."""
    out = []
    for role in ("multiplier", "divisor"):
        val = opts.get(role, 1)
        if not isinstance(val, int) or isinstance(val, bool) or val < 1:
            raise ConfigError(f"{cname}.{aname}: {role} must be a positive integer, got {val!r}")
        out.append(val)
    return out[0], out[1]


def _extras(cname, ccfg, ep_id):
    """Attributes of the device in a standard cluster (extra: {0xF001: {name, type, source, write ...}}):
    catalog-like entries, and the cluster's config with each one's options under its name."""
    extra = ccfg.get("extra")
    if not extra:
        return {}, ccfg
    if not isinstance(extra, dict):
        raise ConfigError(f"endpoint {ep_id}/{cname}: extra: is {{attribute id: {{name, type, source}}}}")
    attrs, ccfg = {}, dict(ccfg)
    for aid, d in extra.items():
        where = f"endpoint {ep_id}/{cname} extra {aid!r}"
        if not isinstance(aid, int) or not 0 <= aid <= 0xFFFF:
            raise ConfigError(f"{where}: the attribute id is a number 0..0xFFFF")
        if not isinstance(d, dict) or "name" not in d or "type" not in d:
            raise ConfigError(f"{where}: name: and type: are required")
        name, typ = str(d["name"]), d["type"]
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ConfigError(f"{where}: name '{name}' is lowercase letters, digits and _")
        if typ not in CUSTOM_TYPES or typ == "float":
            raise ConfigError(f"{where}: type '{typ}' is none of "
                              f"{', '.join(t for t in CUSTOM_TYPES if t != 'float')}")
        if name in ccfg or any(a["id"] == aid for a in attrs.values()):
            raise ConfigError(f"{where}: '{name}' or its id is used twice")
        if "source" not in d:
            raise ConfigError(f"{where}: source: is required (a channel of a component)")
        zt, ct, _ = CUSTOM_TYPES[typ]
        lo, hi = {"uint8_t": (0, 255), "int8_t": (-128, 127), "uint16_t": (0, 0xFFFF), "int16_t": (-32768, 32767),
                  "uint32_t": (0, 0xFFFFFFFF), "int32_t": (-2 ** 31, 2 ** 31 - 1)}[ct]
        access = "RWR" if d.get("write") else "RR"
        a = {"id": f"0x{aid:04X}", "type": zt, "c_type": ct, "access": access, "channel": "", "scale": 1,
             "min": lo, "max": hi, "extra": True, "report": {"min": "10s", "max": "5min", "change": 0}}
        attrs[name] = a
        ccfg[name] = {k: v for k, v in d.items() if k not in ("name", "type")}
    return attrs, ccfg


def _map_table(cname, aname, raw, a):
    """A map {datapoint value: attribute value} as pairs of numbers; the attribute side may name the
    attribute's enum values (system_mode: heat)."""
    if not isinstance(raw, dict) or not raw:
        raise ConfigError(f"{cname}.{aname}: map: is {{datapoint value: attribute value}}")
    enum = a.get("enum", {})
    out = []
    for k, v in raw.items():
        if isinstance(k, bool):
            k = int(k)
        if not isinstance(k, int):
            raise ConfigError(f"{cname}.{aname}: map key {k!r} is a number or a boolean")
        if isinstance(v, bool):           # YAML 1.1 reads the words off and on as booleans
            name = "on" if v else "off"
            v = enum[name] if name in enum else int(v)
        if isinstance(v, str):
            if v not in enum:
                raise ConfigError(f"{cname}.{aname}: map value '{v}' is none of "
                                  f"{', '.join(enum) or '(this attribute has no names: use numbers)'}")
            v = enum[v]
        if not isinstance(v, int):
            raise ConfigError(f"{cname}.{aname}: map value {v!r} is a number or a name")
        if not a["min"] <= v <= a["max"]:
            raise ConfigError(f"{cname}.{aname}: map value {v} is out of the attribute's range")
        out.append((k, v))
    return out


def _write_and_map(ctx, ep_id, cname, aname, a, comp, chan, opts, at):
    """The binding's write: and map:. Returns (map or None, writes); a writable attribute whose binding does
    not write is read-only."""
    where = f"endpoint {ep_id}/{cname}.{aname}"
    wr = bool(opts.get("write", False))
    c = ctx.comps[comp]
    d = next((x for x in c.get("dps", []) if x["name"] == chan), None)
    if wr:
        if "W" not in a["access"]:
            raise ConfigError(f"{where}: the attribute is read-only, it takes no write:")
        if d is None:
            raise ConfigError(f"{where}: component '{comp}' takes no writes")
        if not d["write"]:
            raise ConfigError(f"{where}: channel '{chan}' of '{comp}' has no write: true")
    else:
        at["access"] = ACCESS[{"RW": "R", "RWR": "RR"}.get(a["access"], a["access"])]
    mp = opts.get("map")
    if mp is None:
        return None, wr
    if d is None or (d["num"], d["den"]) != (1000, 1):
        raise ConfigError(f"{where}: map: needs a datapoint channel that counts whole values (per_count: 1)")
    table = _map_table(cname, aname, mp, a)
    if wr and len({v for _, v in table}) != len(table):
        raise ConfigError(f"{where}: a map that is written must be reversible: a value is on two datapoint values")
    return table, wr


def _write_of(ep_id, cat, a, comp, chan, div, c, bmap):
    """What the generated code does when the coordinator writes this attribute."""
    where = f"endpoint {ep_id}/{cat['name']}.{chan}"
    d = next(x for x in c["dps"] if x["name"] == chan)
    if a["c_type"] == "float":
        raise ConfigError(f"{where}: a float attribute cannot be written")
    w = {"ep": ep_id, "cluster": cat["id"], "attr": a["id"], "c_type": a["c_type"], "zcl_type": a["type"],
         "comp": c["id"],
         "chan": chan, "dp": d["dp"], "dp_type": d["type"], "lo": d["lo"], "hi": d["hi"],
         "num": d["num"], "den": d["den"], "map": None}
    if bmap is not None:
        w["map"] = [(v, k) for k, v in bmap]                 # attribute value -> datapoint value
        return w
    # datapoint count = attribute count * div (milli-units per attribute count) * den / num
    mul, den = div * d["den"], d["num"]
    g = math.gcd(mul, den)
    mul, den = mul // g, den // g
    if mul * den >= 2 ** 31:
        raise ConfigError(f"{where}: the write conversion {mul}/{den} does not fit 32 bits")
    w["mul"], w["den2"] = mul, den
    return w


def _pair_of(cat, a, opts, cname, aname):
    """multiplier and divisor of a measured attribute: the catalog's, or the binding's own."""
    out = []
    for role in ("multiplier", "divisor"):
        pa = cat["attributes"][a["pair"][role]]
        val = opts.get(role, pa["const"])
        if not isinstance(val, int) or isinstance(val, bool) or val < 1:
            raise ConfigError(f"{cname}.{aname}: {role} must be a positive integer, got {val!r}")
        limit = {"UINT16": 0xFFFF, "UINT24": 0xFFFFFF}.get(pa["type"], 0xFFFF)
        if val > limit:
            raise ConfigError(f"{cname}.{aname}: {role} {val} does not fit {pa['type']}")
        out.append(val)
    return out[0], out[1]


def _first_measured(cat):
    for n, a in cat["attributes"].items():
        if "channel" in a:
            return n


def render(cfg: Config, out: Path, base: Path | None = None) -> dict:
    r = resolve(cfg)
    chip, ctx, z = r["chip"], r["ctx"], cfg.zigbee
    sleep = chip.d.get("sleep") or {}
    out.mkdir(parents=True, exist_ok=True)
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(DATA / "templates")),
                             keep_trailing_newline=True, trim_blocks=True, lstrip_blocks=True,
                             undefined=jinja2.StrictUndefined)
    env.filters["hex"] = lambda v: f"0x{int(v):X}"

    # runtime sources
    rt = out / "runtime"
    if rt.exists():
        shutil.rmtree(rt)
    shutil.copytree(DATA / "runtime", rt)

    manufacturer_code = z.manufacturer_code or chip.d.get("manufacturer_code")
    kconfig = list(dict.fromkeys(ctx.kconfig))
    kconfig += [f"CONFIG_ZIGBEE_ZCL_REPORTING_TABLE_SIZE={max(len(r['defaults']) + len(r['onoffs']) + 3, 4)}"]
    if manufacturer_code is not None:       # else the SoC's default of the stack
        kconfig += [f"CONFIG_ZIGBEE_MANUFACTURER_CODE=0x{manufacturer_code:X}"]
    kconfig += ["CONFIG_ZIGBEE_OTA=y" if chip.d.get("ota", True) else "CONFIG_ZIGBEE_OTA=n"]
    if chip.d.get("build", {}).get("driver") == "sysbuild":
        kconfig += [f'CONFIG_MCUBOOT_IMGTOOL_SIGN_VERSION="{z.version}"']
    kconfig += chip.d.get("kconfig_all", [])
    # the search window of the zephyr-zigbee module: a device out of the network looks for one only in it
    kconfig += ["CONFIG_ZIGBEE_SEARCH_WINDOW=y", f"CONFIG_ZIGBEE_SEARCH_WINDOW_MS={r['service']['search_ms']}",
                f"CONFIG_ZIGBEE_SEARCH_AT_BOOT={'y' if r['service']['on_boot'] else 'n'}",
                f"CONFIG_ZIGBEE_SEARCH_AT_POWER_ON={'y' if r['service']['on_power_on'] else 'n'}"]
    if z.role == "end_device":
        kconfig += [f"CONFIG_ZIGBEE_ED_POLL_INTERVAL_MS={r['poll_interval'] * 1000}"]
        if r["sleepy"]:
            kconfig += sleep.get("kconfig", [])
            kconfig += sleep.get("retained_kconfig", [])
    if not z.debug:
        kconfig += (["CONFIG_CONSOLE=n", "CONFIG_UART_CONSOLE=n"] if ctx.needs_serial
                    else ["CONFIG_SERIAL=n", "CONFIG_CONSOLE=n", "CONFIG_UART_CONSOLE=n"])
    kconfig = [k if k.startswith("CONFIG_") else "CONFIG_" + k for k in kconfig]

    ota_type = z.ota_image_type
    if z.role == "router":
        role_conf = "router"
    elif not r["sleepy"]:
        role_conf = "end_device_awake"
    else:
        role_conf = "end_device_deep_system_on" if sleep.get("mode") in {"system_on", "deep_system_on"} else "end_device"
    zb_ctx = dict(r, z=z, role_conf=role_conf, ident=ident, ota_type=ota_type, manufacturer_code=manufacturer_code,
                  sleep=sleep, GROUP_MAX=r["group_max"], pwr={"battery": 3, "mains": 1}[r["power"]],
                  comps=ctx.comps, name=z.name, COMMON=COMMON_CLUSTERS,
                  measure_ms=1000 * (z.measure_interval or (r["poll_interval"] if (r["sleepy"] or z.role == "end_device") else 1)))

    plugin_files = []
    for rel in cfg.plugins:
        src = (base or Path.cwd()) / rel
        if not src.is_file():
            raise ConfigError(f"plugin '{rel}' not found (relative to the YAML: {src})")
        dst = out / "plugins" / Path(rel).name
        dst.parent.mkdir(exist_ok=True)
        shutil.copy(src, dst)
        plugin_files.append(f"plugins/{dst.name}")
    zb_ctx["plugin_files"] = plugin_files

    # devicetree overlay
    base = jinja2.Template((chip.dir / "base.dtsi.j2").read_text()).render(name=z.name, ports=r["ports"],
                                                                         sleepy=r["sleepy"])
    (out / f"{chip.overlay_name}.overlay").write_text(base + "\n" + "\n".join(ctx.overlay) + "\n"
                                               + "\n".join(r["overlay_tail"]))

    (out / "prj.conf").write_text("# Generated by freesbee-builder. Do not edit.\n"
                                  + "\n".join(dict.fromkeys(k if "=" in k else k + "=y" for k in kconfig)) + "\n")
    (out / "version.txt").write_text(z.version + "\n")
    (out / "CMakeLists.txt").write_text(env.get_template("CMakeLists.txt.j2").render(**zb_ctx))
    (out / "zb_user.h").write_text(env.get_template("zb_user.h.j2").render(**zb_ctx))
    (out / "zb_gen.h").write_text(env.get_template("zb_gen.h.j2").render(**zb_ctx))
    (out / "zb_device.c").write_text(env.get_template("zb_device.c.j2").render(**zb_ctx))

    # loader (MCUboot) config of the chip
    wh = chip.d.get("wake_header")
    (out / "chip_wake.h").write_text((chip.dir / wh).read_text() if wh else
        "#pragma once\n#include <stdbool.h>\n#include <zephyr/drivers/gpio.h>\nstatic inline bool zbr_chip_cold_boot(void) { return true; }\nstatic inline void zbr_chip_wake_arm(const struct gpio_dt_spec *s) { (void)s; }\n")
    if chip.d.get("loader"):
        (out / "loader.conf").write_text("\n".join(chip.d["loader"]["conf"]) + "\n")
        if "overlay" in chip.d["loader"]:           # the sysbuild chips only configure MCUboot, their board has its own
            shutil.copy(chip.dir / chip.d["loader"]["overlay"], out / "loader.overlay")

    info = {"name": z.name, "chip": chip.name, "board": chip.board, "snippet": chip.d.get("snippet"),
            "flash": chip.d["flash"], "build": chip.d.get("build", {"driver": "two_step"}),
            "toolchain": chip.d.get("toolchain", "tc32_llvm"), "ota": chip.d.get("ota", True), "version": z.version, "manufacturer_code": manufacturer_code,
            "ota_image_type": ota_type}
    (out / "build_info.json").write_text(json.dumps(info, indent=2) + "\n")
    return info
