Porcupine Demo
**************

A local demo application for the Morse Micro ``mmecs03`` board (Porcupine) using
`Infuse-IoT <https://github.com/Embeint/infuse-sdk>`_.

Getting Started
===============

The setup guides are in ``doc``. Follow them in this order, skipping the ones that don't apply:

1. `doc/wsl_setup.md <doc/wsl_setup.md>`_ (only when running the demo services in WSL2 on
   Windows): mirrored networking and the Hyper-V firewall rules that let devices reach WSL.
2. `doc/base_setup.md <doc/base_setup.md>`_: the Python environment, this repository, and running
   the demo services with ``infuse demo_controller``. This is enough to run the demo against
   devices that are already flashed.
3. `doc/virtual_screen_setup.md <doc/virtual_screen_setup.md>`_: the west workspace and firmware
   builds, and a virtual grid of ``native_sim`` devices that runs the demo without hardware.
4. `doc/bench_setup.md <doc/bench_setup.md>`_: building, flashing and validating a handful of
   ``mmecs03`` boards, for testing changes before they go onto the full grid.

`doc/demo_configuration.md <doc/demo_configuration.md>`_ is the reference for the demo
configuration file, and for building matching firmware releases with ``demo_build.py``. Use it
alongside any of the guides above.

Workspace
=========

The guides clone this repository into ``~/porcupine/workspace`` and then turn that directory into
the west workspace, with this repository as the manifest:

.. code-block:: console

   mkdir -p ~/porcupine/workspace
   cd ~/porcupine/workspace
   git clone git@github.com:MorseMicroLabs/porcupine-demo.git
   west init -l porcupine-demo
   west update
