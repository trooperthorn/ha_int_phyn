"""Test fixtures for the Phyn integration.

The Home Assistant test harness (pytest-homeassistant) loads as a pytest
plugin when it is installed (CI installs it via requirements_test.txt), and
its ``hass`` fixture enables custom integrations by default. Pure unit tests,
such as JNAP parsing and blueprint and manifest validation, run without it;
tests that need it skip themselves when it is missing.
"""
import sys
from pathlib import Path

# Add the project root to the Python path so imports work
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))
