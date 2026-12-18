# Code developed with AI assistance.

import struct

import pytest

from socs.agents.modbus.agent import (ModbusDevice, ReadBlock, interp_float,
                                      interp_signed_double_reg,
                                      interp_signed_quad_reg,
                                      interp_unsigned_double_reg,
                                      interp_unsigned_quad_reg,
                                      make_bin_reader, twos)

# Same as the "Configuration Example" in docs/agents/modbus.rst
EXAMPLE_CONFIG = """\
read_len: 6
read_start: 3150
read_type: input
registers:
  Temp:
    offset: 0
    read_as: 32S
    scale: .01
    units: "degC"
  Humidity:
    offset: 2
    read_as: 32U
    scale: .01
    units: "%"
  Alarms:
    offset: 4
    read_as: 32U
    units: ""
  EStop:
    offset: 4
    read_as: bin 1
    units: ""
  GasSensorAlarm:
    offset: 4
    read_as: bin 2
    units: ""
block_name: SampleBlock
"""


def float_to_regs(value):
    """Split a single precision float into two 16 bit registers, most
    significant register first."""
    raw = struct.unpack('!I', struct.pack('!f', value))[0]
    return raw >> 16, raw & 0xFFFF


class FakeClient:
    """Stand-in for pyModbusTCP's ModbusClient that returns fixed registers."""

    def __init__(self, registers):
        self.registers = registers
        self.last_error_as_txt = 'timeout error'
        self.last_except = 0

    def read_holding_registers(self, start, length):
        return self.registers

    def read_input_registers(self, start, length):
        return self.registers


# Conversion functions


@pytest.mark.parametrize('val,num_bytes,expected', [
    (0x0000, 2, 0),
    (0x0001, 2, 1),
    (0x7FFF, 2, 32767),
    (0x8000, 2, -32768),
    (0xFFFF, 2, -1),
    (0xFFFFFFFF, 4, -1),
    (0x80000000, 4, -2**31),
])
def test_twos(val, num_bytes, expected):
    assert twos(val, num_bytes) == expected


@pytest.mark.parametrize('r1,r2,expected', [
    (0x0000, 0x0000, 0),
    (0x0000, 0x0005, 5),
    (0x0001, 0x0000, 65536),
    (0x0001, 0x0002, 65538),
    (0xFFFF, 0xFFFF, 2**32 - 1),
])
def test_interp_unsigned_double_reg(r1, r2, expected):
    assert interp_unsigned_double_reg(r1, r2) == expected


@pytest.mark.parametrize('r1,r2,expected', [
    (0x0000, 0x0005, 5),
    (0x7FFF, 0xFFFF, 2**31 - 1),
    (0x8000, 0x0000, -2**31),
    (0xFFFF, 0xFFFF, -1),
    (0xFFFF, 0xFFFE, -2),
])
def test_interp_signed_double_reg(r1, r2, expected):
    assert interp_signed_double_reg(r1, r2) == expected


@pytest.mark.parametrize('r1,r2,expected', [
    (0x3F80, 0x0000, 1.0),
    (0xC020, 0x0000, -2.5),
    (0x0000, 0x0000, 0.0),
    (0x4248, 0x0000, 50.0),
])
def test_interp_float(r1, r2, expected):
    assert interp_float(r1, r2) == expected


def test_interp_float_round_trip():
    r1, r2 = float_to_regs(230.7)
    assert interp_float(r1, r2) == pytest.approx(230.7, rel=1e-6)


@pytest.mark.parametrize('regs,expected', [
    ((0, 0, 0, 1), 1),
    ((0, 0, 1, 0), 2**16),
    ((0, 1, 0, 0), 2**32),
    ((1, 0, 0, 0), 2**48),
    ((0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF), 2**64 - 1),
])
def test_interp_unsigned_quad_reg(regs, expected):
    assert interp_unsigned_quad_reg(*regs) == expected


@pytest.mark.parametrize('regs,expected', [
    ((0, 0, 0, 1), 1),
    ((0x7FFF, 0xFFFF, 0xFFFF, 0xFFFF), 2**63 - 1),
    ((0x8000, 0, 0, 0), -2**63),
    ((0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF), -1),
])
def test_interp_signed_quad_reg(regs, expected):
    assert interp_signed_quad_reg(*regs) == expected


# Bit readers


@pytest.mark.parametrize('spec,register,expected', [
    ('bin 1', 0b0001, 1),
    ('bin 1', 0b0010, 0),
    ('bin 2', 0b0010, 1),
    ('bin 16', 0x8000, 1),
    ('bin 16', 0x7FFF, 0),
    ('bin 1-4', 0x00AB, 0xB),
    ('bin 5-8', 0x00AB, 0xA),
    ('bin 9-16', 0xAB00, 0xAB),
    ('bin 1-16', 0x1234, 0x1234),
])
def test_make_bin_reader(spec, register, expected):
    reader = make_bin_reader(0, spec)
    assert reader([register]) == expected


def test_make_bin_reader_uses_offset():
    reader = make_bin_reader(1, 'bin 3')
    assert reader([0x0000, 0b0100]) == 1
    assert reader([0xFFFF, 0x0000]) == 0


@pytest.mark.parametrize('spec', [
    'bin',
    'bin x',
    'bin 0',
    'bin 17',
    'bin 4-2',
    'bin 3-3',
    'bin 1-2-3',
])
def test_make_bin_reader_invalid_spec(spec):
    with pytest.raises(ValueError):
        make_bin_reader(0, spec)


# Register blocks


def make_block_config(registers, read_len=10):
    return {'block_name': 'Test Block',
            'read_start': 0,
            'read_len': read_len,
            'read_type': 'holding',
            'registers': registers}


def test_read_block_converts_each_type():
    f1, f2 = float_to_regs(1.5)
    registers = [0x0064,                  # 16U: 100
                 0xFFFE,                  # 16S: -2
                 0x0001, 0x0000,          # 32U: 65536
                 0xFFFF, 0xFFFF,          # 32S: -1
                 f1, f2,                  # 32F: 1.5
                 0b0100,                  # bin 3: 1
                 0x0032]                  # 16U scaled by 0.1: 5.0
    config = make_block_config({
        'u16': {'offset': 0, 'read_as': '16U', 'units': 'V'},
        's16': {'offset': 1, 'read_as': '16S'},
        'u32': {'offset': 2, 'read_as': '32U'},
        's32': {'offset': 4, 'read_as': '32S'},
        'f32': {'offset': 6, 'read_as': '32F'},
        'bit': {'offset': 8, 'read_as': 'bin 3'},
        'scaled': {'offset': 9, 'read_as': '16U', 'scale': 0.1},
    })

    data = ReadBlock(config).read(FakeClient(registers))

    assert data['u16'] == {'value': 100.0, 'units': 'V'}
    assert data['s16']['value'] == -2.0
    assert data['u32']['value'] == 65536.0
    assert data['s32']['value'] == -1.0
    assert data['f32']['value'] == 1.5
    assert data['bit']['value'] == 1.0
    assert data['scaled']['value'] == pytest.approx(5.0)


def test_read_block_64_bit_types():
    config = make_block_config({
        'u64': {'offset': 0, 'read_as': '64U'},
        's64': {'offset': 4, 'read_as': '64S'},
    }, read_len=8)
    registers = [0, 0, 1, 0, 0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF]

    data = ReadBlock(config).read(FakeClient(registers))

    assert data['u64']['value'] == 65536.0
    assert data['s64']['value'] == -1.0


def test_read_block_filters_out_of_range():
    config = make_block_config({
        'low': {'offset': 0, 'read_as': '16U', 'min_val': 10},
        'high': {'offset': 1, 'read_as': '16U', 'max_val': 10},
        'ok': {'offset': 2, 'read_as': '16U', 'min_val': 0, 'max_val': 10},
    }, read_len=3)

    data = ReadBlock(config).read(FakeClient([5, 20, 5]))

    assert 'low' not in data
    assert 'high' not in data
    assert data['ok']['value'] == 5.0


def test_read_block_failed_read_returns_empty():
    config = make_block_config({'u16': {'offset': 0, 'read_as': '16U'}},
                               read_len=1)

    assert ReadBlock(config).read(FakeClient(None)) == {}


@pytest.mark.parametrize('change', [
    {'read_type': 'coil'},
    {'read_len': 0},
    {'read_len': 126},
    {'registers': {}},
    {'registers': {'bad': {'offset': 0, 'read_as': '8U'}}},
    {'registers': {'bad': {'offset': 0, 'read_as': 'bin 17'}}},
    {'registers': {'bad': {'offset': 9, 'read_as': '32U'}}},
    {'registers': {'bad': {'offset': -1, 'read_as': '16U'}}},
    {'registers': {'bad': {'read_as': '16U'}}},
])
def test_read_block_invalid_config(change):
    config = make_block_config({'u16': {'offset': 0, 'read_as': '16U'}})
    config.update(change)
    with pytest.raises(ValueError):
        ReadBlock(config)


def test_build_config_from_example_config(tmp_path, monkeypatch):
    config_dir = tmp_path / 'modbus_configs'
    config_dir.mkdir()
    (config_dir / 'example.yaml').write_text(EXAMPLE_CONFIG)
    monkeypatch.setenv('OCS_CONFIG_DIR', str(tmp_path))

    blocks = ModbusDevice._build_config('modbus_configs')

    assert len(blocks) == 1
    assert blocks[0].name == 'SampleBlock'
    assert len(blocks[0].functions) == 5
