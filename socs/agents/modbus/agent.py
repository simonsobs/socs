# Code developed with AI assistance.

import argparse
import os
import struct
import sys
import time

import txaio
import yaml
from ocs import ocs_agent, site_config
from ocs.ocs_twisted import Pacemaker, TimeoutLock
from pyModbusTCP.client import ModbusClient

byteorder = sys.byteorder


def load_configs(dir_name, config_extension='yaml'):
    """
    Loads all register configuration files from the specified directory (path).
    The configurations are returned as a list of the configurations from
    individual files.

    Parameters
    ----------
    dirname: str
        Directory name (absolute or relative path) to configuration files.
    config_extension: str
        File extension of the configuration files.

    Raises
    ------
    ValueError
        If OCS_CONFIG_DIR is not set, the directory does not exist or
        contains no config files, or a config file cannot be parsed or does
        not contain a mapping.

    """

    config_dir = os.environ.get('OCS_CONFIG_DIR')
    if config_dir is None:
        raise ValueError('OCS_CONFIG_DIR environment variable is not set.')
    path = os.path.join(config_dir, dir_name)
    if not os.path.isdir(path):
        raise ValueError(f'Config directory {path} does not exist.')

    # Only load files ending in config_extension, in a fixed order
    configs = sorted(f for f in os.listdir(path)
                     if f.endswith(config_extension))
    if not configs:
        raise ValueError(f'No {config_extension} config files found in '
                         f'{path}.')

    all_configs = []
    for f_name in configs:
        read_config = os.path.join(path, f_name)
        with open(read_config) as f:
            try:
                data = yaml.load(f, Loader=yaml.SafeLoader)
            except yaml.YAMLError as e:
                raise ValueError(f'Could not parse {read_config}: {e}') from e
        if not isinstance(data, dict):
            raise ValueError(f'{read_config} does not contain a register '
                             'block configuration.')
        all_configs.append(data)
    return all_configs


def twos(val, num_bytes):
    """Take an unsigned integer representation of a two's complement integer
    and return the correctly signed integer

    Parameters
    ----------
    val: int
        Unsigned integer representation of the number.
    num_bytes: integer
        Number of bytes in the integer representation.

    """
    b = val.to_bytes(num_bytes, byteorder=byteorder, signed=False)
    return int.from_bytes(b, byteorder=byteorder, signed=True)


def interp_unsigned_double_reg(r1, r2):
    """
    Take two 16 bit register values and combine them assuming we really wanted
    to read a 32 bit unsigned register

    Parameters
    ----------
    r1: int
        First 16 bit register value.
    r2: int
        Second 16 bit register value.
    """

    return (r1 << 16) + r2


def interp_signed_double_reg(r1, r2):
    """
    Take two 16 bit register values and combine them assuming we really wanted
    to read a 32 bit signed register

    Parameters
    ----------
    r1: int
        First 16 bit register value.
    r2: int
        Second 16 bit register value.
    """
    return twos(interp_unsigned_double_reg(r1, r2), 4)


def interp_float(r1, r2):
    """
    Take two 16 bit register values and combine them assuming we really wanted
    to read a 32 bit
    (single precision) float.

    Parameters
    ----------
    r1: int
        First 16 bit register value.
    r2: int
        Second 16 bit register value.
    """
    val = interp_unsigned_double_reg(r1, r2)

    val = struct.unpack('!f', struct.pack('!I', val))[0]
    return val


def interp_unsigned_quad_reg(r1, r2, r3, r4):
    """
    Take four 16 bit register values and combine them assuming we really wanted
    to read a 64 bit unsigned register (most significant register first)

    Parameters
    ----------
    r1: int
        First 16 bit register value.
    r2: int
        Second 16 bit register value.
    r3: int
        Third 16 bit register value.
    r4: int
        Fourth 16 bit register value.
    """

    return (interp_unsigned_double_reg(r1, r2) << 32) + \
        interp_unsigned_double_reg(r3, r4)


def interp_signed_quad_reg(r1, r2, r3, r4):
    """
    Take four 16 bit register values and combine them assuming we really wanted
    to read a 64 bit signed register (most significant register first)

    Parameters
    ----------
    r1: int
        First 16 bit register value.
    r2: int
        Second 16 bit register value.
    r3: int
        Third 16 bit register value.
    r4: int
        Fourth 16 bit register value.
    """
    return twos(interp_unsigned_quad_reg(r1, r2, r3, r4), 8)


def make_bin_reader(offset, spec):
    """Read an individual bit or continuous range of bits out of the 2 byte
    register.
    A single bit can be specified as a single number between 1 and 16, and a
    range can
    be specified with a dash, i.e. X-Y where both X and Y are in the range
    1 to 16 and X < Y. In either case the bit or range of bits will be returned
    as an integer.

    Parameters
    ----------
    offset: int
        Offset to the register byte to read.
    spec: string
        Specification of which bits to read; see above.
    """

    try:
        spec = spec.split(' ')[1:]
        spec = spec[0].split('-')
        spec = [int(s) for s in spec]
    except (IndexError, ValueError):
        raise ValueError(f'Cannot read binary read_as specification "{spec}"; '
                         'use "bin X" or "bin X-Y".')
    if not all(1 <= s <= 16 for s in spec):
        raise ValueError('Bits in binary read_as specification must be '
                         'between 1 and 16.')
    if len(spec) == 1:
        # Process individual bit
        spec = spec[0]
        # The mask leaves only the desired bit
        mask = sum([1 << s for s in range(spec - 1, spec)])

        def reader(val):
            return (val[offset] & mask) >> spec - 1
        return reader
    elif len(spec) == 2:
        # Process range
        low = spec[0]
        high = spec[1]
        if low >= high:
            raise ValueError(('First bit in range specification must be '
                              'smaller than last.'))
        # The mask leaves only the desired bits
        mask = sum([1 << s for s in range(low - 1, high)])

        def reader(val):
            return (val[offset] & mask) >> low - 1
        return reader
    else:
        raise ValueError(('Cannot read binary read_as specification; use'
                          'single bit or continuous range.'))


class ReadBlock(object):
    """
    An object for reading, converting, and evaluating information from a single
    contiouous block of registers.

    Parameters
    ----------
    config: dict
        The register configuration specification for this block of registers.
    error_out_of_range : bin
        True if values out of specified range should automatically be converted
        to the error value.
    filter_errors : bin
        True if values equal to the error value should be removed from the data
        and not returned.

    Attributes
    ----------
    functions : list
        List of functions used to interpret the registers returned in this
        block.
    error_val :
        Value representing erroneous information.
    rconfigs : list
        Register configurations for this block.
    """

    # Number of registers used by each read_as type ('bin ...' uses 1)
    read_as_sizes = {'16U': 1, '16S': 1, '32U': 2, '32S': 2, '32F': 2,
                     '64U': 4, '64S': 4}

    def __init__(self, config, error_out_of_range=True, filter_errors=True):
        self.name = config.get('block_name', '<unnamed block>')
        try:
            self._parse_config(config)
        except (KeyError, TypeError, ValueError) as e:
            if isinstance(e, KeyError):
                e = f'missing required key {e}'
            raise ValueError(f'Invalid config for block {self.name}: {e}')

        self.functions = []
        self.error_val = None
        self.error_out_of_range = error_out_of_range
        self.filter_errors = filter_errors
        for i in self.rconfigs:
            self.functions.append(self.build_reader_function(i,
                                                             self.rconfigs[i]))

    def _parse_config(self, config):
        '''Read the block settings from config and check that every register
        fits inside the block, so mistakes are caught before any read.'''

        self.name = config['block_name']

        self.read_start = config['read_start']

        self.read_len = config['read_len']
        if not isinstance(self.read_len, int) or not 1 <= self.read_len <= 125:
            raise ValueError(f'read_len must be an integer from 1 to 125, '
                             f'not {self.read_len}')
        if config['read_type'] not in ('input', 'holding'):
            raise ValueError(f'read_type must be "input" or "holding", not '
                             f'"{config["read_type"]}"')
        self.read_type = config['read_type']

        self.rconfigs = config['registers']
        if not isinstance(self.rconfigs, dict) or not self.rconfigs:
            raise ValueError('registers must be a non-empty mapping')
        for name, rconfig in self.rconfigs.items():
            offset = rconfig['offset']
            read_as = str(rconfig['read_as'])
            if read_as.startswith('bin'):
                make_bin_reader(0, read_as)  # Raises if the spec is invalid
                size = 1
            elif read_as in self.read_as_sizes:
                size = self.read_as_sizes[read_as]
            else:
                raise ValueError(f'register {name}: unknown read_as '
                                 f'"{read_as}"')
            if not isinstance(offset, int) or offset < 0 or \
                    offset + size > self.read_len:
                raise ValueError(f'register {name}: offset {offset} with '
                                 f'read_as {read_as} does not fit in read_len '
                                 f'{self.read_len}')

    def build_reader_function(self, name, rconfig):
        '''Build and return a closure around a function that converts a
        specified piece of information from the block'''

        offset = rconfig['offset']

        if rconfig['read_as'] == '16U':
            def evaluator(registers):
                return registers[offset]
        elif rconfig['read_as'] == '16S':
            def evaluator(registers):
                return twos(registers[offset], 2)
        elif rconfig['read_as'] == '32U':
            def evaluator(registers):
                return interp_unsigned_double_reg(registers[offset],
                                                  registers[offset + 1])
        elif rconfig['read_as'] == '32S':
            def evaluator(registers):
                return interp_signed_double_reg(registers[offset],
                                                registers[offset + 1])
        elif rconfig['read_as'] == '32F':
            def evaluator(registers):
                return interp_float(registers[offset], registers[offset + 1])
        elif rconfig['read_as'] == '64U':
            def evaluator(registers):
                return interp_unsigned_quad_reg(registers[offset],
                                                registers[offset + 1], registers[offset + 2],
                                                registers[offset + 3])
        elif rconfig['read_as'] == '64S':
            def evaluator(registers):
                return interp_signed_quad_reg(registers[offset],
                                              registers[offset + 1], registers[offset + 2],
                                              registers[offset + 3])
        else:
            # read_as is checked in _parse_config, so this is a 'bin' spec
            evaluator = make_bin_reader(offset, rconfig['read_as'])

        units = rconfig.get('units', '')

        def process(registers):
            # Errors are caught per register so one bad value does not lose
            # the rest of the block
            try:
                val = evaluator(registers)
                if 'scale' in rconfig:
                    val = val * rconfig['scale']

                if self.error_out_of_range:
                    if 'min_val' in rconfig and val < rconfig['min_val']:
                        val = self.error_val
                    elif 'max_val' in rconfig and val > rconfig['max_val']:
                        val = self.error_val

                if 'special' in rconfig:
                    if rconfig['special'] == 'TIMEDIFF_SEC':
                        val = val - time.time()

                if val != self.error_val or not self.filter_errors:
                    if val is not None:
                        val = float(val)
                    return {name: {'value': val, 'units': units}}
                else:
                    return None
            except Exception as e:
                print(f'{self.name}: error processing {name}: {e}')
                return None

        return process

    def read(self, client):
        # Perform the read for the entire block
        if self.read_type == 'input':
            registers = client.read_input_registers(self.read_start,
                                                    self.read_len)
        else:
            registers = client.read_holding_registers(self.read_start,
                                                      self.read_len)

        # pyModbusTCP returns None on a failed request (timeout, connection
        # error or Modbus exception) rather than raising
        if registers is None:
            reason = client.last_error_as_txt
            if client.last_except:
                reason += f' ({client.last_except_as_txt})'
            print(f'{self.name}: {self.read_type} read of {self.read_len} '
                  f'registers at {self.read_start} failed: {reason}')
            return {}

        return_data = {}
        # Iterate through the functions that convert and return the
        # individual pieces of data from this block
        for f in self.functions:
            this_data = f(registers)
            if this_data is not None:
                return_data.update(this_data)

        return return_data


class ModbusDevice:
    """Functions to communicate with the modbus device

    Parameters
    ----------
    host : str
        Address of the modbus device.
    port : int
        Port to the device.
    config_dir : string
        Directory of .yaml configuration files, relative to $OCS_CONFIG_DIR,
        that specify blocks of registers to read and how to convert them into
        usable data.
    block_space_time : float
        Amount of time (in seconds) to wait between issuing separate
        read_multiple_registers commands to the device. Some devices crash
        without this waiting period.
    unit_id : int
        The Modbus unit id to use when communicating with the device.
    timeout : float
        Timeout in seconds for communication with the device.

    Attributes
    ----------
    read_blocks : list
        List of ReadBlock objects that represent the different continuous
        register locations to read from as specified in the config files.
    client : ModbusClient
        ModbusClient object that initializes connection
    """

    def __init__(self, host, port, config_dir, block_space_time=.1, unit_id=1,
                 timeout=1.):
        self.host = host
        self.port = port
        self.unit_id = int(unit_id)
        self.timeout = float(timeout)
        self.read_blocks = self._build_config(config_dir)
        self.block_space_time = block_space_time
        self.client = ModbusClient(self.host, self.port, unit_id=self.unit_id,
                                   timeout=timeout, auto_open=True, auto_close=False)
        self.client.open()

    @staticmethod
    def _build_config(config_dir):
        read_config = load_configs(config_dir)
        read_blocks = []
        for block in read_config:
            read_blocks.append(ReadBlock(block))
        return read_blocks

    def read_cycle(self):
        this_cycle_data = {}
        for i, val in enumerate(self.read_blocks):
            data = self._read_regs(val)
            this_cycle_data.update(data)
            time.sleep(self.block_space_time)  # A gap in time is required
            # between individual requests, i.e. a pause between reading each
            # read_multiple_registers command.

        return this_cycle_data

    def _read_regs(self, register_block_object):
        try:
            data = register_block_object.read(self.client)
        except Exception as e:
            print(f'{register_block_object.name}: error in read: {e}')
            return {}
        return data


class ModbusDeviceAgent:
    """Monitor the modbus device via ModBus.

    Parameters
    ----------
    agent : OCSAgent
        OCSAgent object which forms this Agent
    configdir : str
        Directory where .yaml configuration files specific to this device
        instance are stored.
    host : str
        Address of the device.
    port : int
        Port of the device, default to 5021.
    sample_interval : float
        Time between samples in seconds.
    unit_id : int
        The Modbus unit id to use when communicating with the device.
    timeout : float
        Timeout in seconds for communication with the device.

    Attributes
    ----------
    agent : OCSAgent
        OCSAgent object which forms this Agent
    take_data : bool
        Tracks whether or not the agent is actively acquiring data.
    log : txaio.tx.Logger
        txaio logger object, created by the OCSAgent
    """

    def __init__(self, agent, configdir, host='localhost', port=5021,
                 sample_interval=10., unit_id=1, timeout=1.):

        self.host = host
        self.port = port
        self.unit_id = unit_id
        self.timeout = timeout
        self.agent: ocs_agent.OCSAgent = agent
        self.log = agent.log
        self.lock = TimeoutLock()

        self.configdir = configdir
        # Fail at startup if any register config is invalid, rather than at
        # the first connection attempt
        for block in load_configs(configdir):
            ReadBlock(block)

        self.pacemaker_freq = 1. / sample_interval

        self.initialized = False
        self.take_data = False

        self.modbus_device = None

        agg_params = {
            'frame_length': 10 * 60  # [sec]
        }
        self.agent.register_feed('modbus_device',
                                 record=True,
                                 agg_params=agg_params,
                                 buffer_time=0)

    def _connect(self):
        """connect()
        Instantiates modbus device object on first use, otherwise reopens its
        connection, and checks if client is open
        """

        if self.modbus_device is None:
            self.modbus_device = ModbusDevice(self.host, self.port,
                                              config_dir=self.configdir, unit_id=self.unit_id,
                                              timeout=self.timeout)
        else:
            # Reuse the existing device so the old socket is closed rather
            # than leaked, and the configs are not re-read
            self.modbus_device.client.close()
            self.modbus_device.client.open()
        if self.modbus_device.client.is_open:
            self.initialized = True
        else:
            self.initialized = False

    @ocs_agent.param('auto_acquire', default=False, type=bool)
    def init_mbdevice(self, session, params=None):
        """init_mbdevice(auto_acquire=False)

        **Task** - Perform first time setup of the device.

        Parameters:
            auto_acquire (bool, optional): Starts data acquisition after
                initialization if True. Defaults to False.

        """

        if self.initialized:
            return True, "Already initialized."

        with self.lock.acquire_timeout(3, job='init') as acquired:
            if not acquired:
                self.log.warn("Could not start init because "
                              "{} is already running".format(self.lock.job))
                return False, "Could not acquire lock."

            session.set_status('starting')

            self._connect()
            if not self.initialized:
                return False, 'Could not connect to device.'

        # Start data acquisition if requested
        if params['auto_acquire']:
            self.agent.start('acq')

        return True, 'Device initialized.'

    @ocs_agent.param('_')
    def acq(self, session, params=None):
        """acq()

        **Process** - Start data acquisition.

        Notes
        -----
        The most recent data collected is stored in session data in the
        structure::

            >>> response.session['data']
            {"fields":
                {'Engine_oil_pressure': 100.0,
                 'Engine_coolant_temperature': 20.0,
                 ...},
             "connection": {'last_attempt': 1680812613.939653,
                            'connected': True},
             "address": '10.10.10.5',
             "timestamp": 1680812613.9314508}

        The keys in "fields" are the register names defined in the register
        configuration files, so they depend on the device being monitored.
        Each value is the reading of that register from the latest read cycle
        as a float, after any scaling. "fields" is rebuilt every cycle, so a
        register is missing if it could not be read or its value was
        rejected as out of range, and "fields" is empty while the device is
        disconnected. Clients should not assume every register is present.
        See the Configuration section of the Modbus Agent docs page for how
        register names and units are defined.

        "timestamp" is the time of the last successful read cycle, and
        "connection" records the last attempt to reach the device.

        """

        with self.lock.acquire_timeout(0, job='acq') as acquired:
            if not acquired:
                self.log.warn(("Could not start acq because {} is already "
                               "running").format(self.lock.job))
                return False, "Could not acquire lock."

            session.set_status('running')

            self.take_data = True

            session.data = {"fields": {}}

            pm = Pacemaker(self.pacemaker_freq)
            while self.take_data:
                pm.sleep()
                try:
                    self._acq_cycle(session)
                except Exception as e:
                    # Keep acquiring through unexpected errors; force a
                    # reconnect on the next cycle
                    self.log.error('Error in acquisition cycle: {e}', e=e)
                    self.initialized = False

            self.agent.feeds['modbus_device'].flush_buffer()

        return True, 'Acquisition exited cleanly.'

    def _acq_cycle(self, session):
        """Read all register blocks once and publish the results."""
        current_time = time.time()
        data = {
            'timestamp': current_time,
            'connection': {},
            'block_name': 'registers',
            'data': {}
        }
        if self.modbus_device is None or \
                not self.modbus_device.client.is_open:
            self.initialized = False

        # Try to re-initialize if connection lost
        if not self.initialized:
            self._connect()

        # Only get readings if connected
        if self.initialized:
            session.data.update({'connection':
                                 {'last_attempt': time.time(), 'connected': True}})
            session.data['address'] = self.host

            regdata = self.modbus_device.read_cycle()
            # Rebuild fields each cycle so registers that were not read
            # this cycle do not keep stale values
            session.data['fields'] = {}
            if regdata:
                for reg in regdata:
                    data['data'][reg] = regdata[reg]["value"]
                    session.data['fields'][reg] = regdata[reg]['value']
                session.data.update({'timestamp': current_time})
            else:
                self.log.info(('Connection error or error in '
                               'processing data.'))
                self.initialized = False

        # Continue trying to connect
        if not self.initialized:
            session.data['fields'] = {}
            session.data.update({'connection':
                                 {'last_attempt': time.time(), 'connected': False}})
            self.log.info('Trying to reconnect.')
            return

        for field, val in data['data'].items():
            _data = {
                'timestamp': current_time,
                'block_name': field,
                'data': {field: val}
            }
            self.agent.publish_to_feed('modbus_device', _data)

    def _stop_acq(self, session, params=None):
        """
        Stops acq process.
        """
        if self.take_data:
            self.take_data = False
            return True, 'requested to stop taking data.'
        else:
            return False, 'acq is not currently running'


def make_parser(parser=None):
    if parser is None:
        parser = argparse.ArgumentParser()

    pgroup = parser.add_argument_group('Agent Options')
    pgroup.add_argument("--host", help="Address to listen to.")
    pgroup.add_argument("--port", default=5021,
                        help="Port to listen on.")
    pgroup.add_argument('--mode', type=str, choices=['idle', 'init', 'acq'],
                        help="Starting action for the agent.")
    pgroup.add_argument("--configdir", type=str,
                        help="Path to directory containing .yaml config files.")
    pgroup.add_argument("--sample-interval", type=float, default=10.,
                        help="Time between samples in seconds.")
    pgroup.add_argument("--unit-id", type=int, default=1,
                        help="Modbus unit id for module.")
    pgroup.add_argument("--timeout", type=float, default=1,
                        help="Communication timeout period in seconds.")

    return parser


def main(args=None):
    # Start logging
    txaio.start_logging(level=os.environ.get("LOGLEVEL", "info"))

    parser = make_parser()

    # Interpret options in the context of site_config.
    args = site_config.parse_args(agent_class='ModbusDeviceAgent',
                                  parser=parser,
                                  args=args)

    # Automatically acquire data if requested (default)
    init_params = False
    if args.mode == 'init':
        init_params = {'auto_acquire': False}
    elif args.mode == 'acq':
        init_params = {'auto_acquire': True}

    agent, runner = ocs_agent.init_site_agent(args)

    p = ModbusDeviceAgent(agent,
                          configdir=args.configdir,
                          host=args.host,
                          port=int(args.port),
                          sample_interval=args.sample_interval,
                          unit_id=args.unit_id,
                          timeout=args.timeout)

    agent.register_task('init_mbdevice', p.init_mbdevice,
                        startup=init_params)
    agent.register_process('acq', p.acq, p._stop_acq)

    runner.run(agent, auto_reconnect=True)


if __name__ == '__main__':
    main()
