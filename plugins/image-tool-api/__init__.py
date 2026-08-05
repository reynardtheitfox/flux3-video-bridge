if __package__:
    from .image_tool_api.adapter import register
else:
    from image_tool_api.adapter import register

__all__ = ["register"]
