FROM simonsobs/so_smurf_base:v0.1.2

#################################################################
# sodetlib Install
#################################################################
WORKDIR /
RUN git clone https://github.com/simonsobs/sodetlib.git
# allow versioneer to determine sodetlib version safely
USER cryo
RUN git config --global --add safe.directory /sodetlib
USER root
WORKDIR /sodetlib
RUN git checkout v0.7.0  # rogue 6 support
RUN pip3 install -U pip
RUN pip3 install -e .
RUN pip3 install -r requirements.txt

ENV OCS_CONFIG_DIR=/config

ENV PYTHONUNBUFFERED=1

# SOCS installation
RUN python3 -m pip install git+https://github.com/simonsobs/socs.git@main

RUN python3 -m pip install dumb-init

ENTRYPOINT ["dumb-init", "ocs-agent-cli"]
