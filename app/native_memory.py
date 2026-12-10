"""Native Basic Memory with inference delegated to its existing parent worker."""
from shared_inference import install_native_providers
install_native_providers()
from basic_memory.cli.main import app
app()
