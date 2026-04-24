from dify_plugin import DifyPluginEnv, Plugin

from tools.validate_vlm import ValidateVlmTool


def main():
    plugin = Plugin(DifyPluginEnv(MAX_REQUEST_TIMEOUT=120))
    plugin.run()


if __name__ == "__main__":
    main()
