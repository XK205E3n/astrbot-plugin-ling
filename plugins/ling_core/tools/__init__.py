"""翎的工具。每个模块定义 FunctionTool 子类，并在这里加进 ALL。"""
from .. import runtime
from .draw import DrawTool
from .gallery import GalleryTool
from .style import StyleTool, context_block
from .recall import RecallTool
from .fetch import FetchTool
from .search import SearchTool
from .moegirl import MoegirlTool
from .sticker import StickerTool
from .remember import RememberTool
from .architecture import ArchitectureTool
from .python import PythonTool
from .job import job_tool
from .stats import RuntimeStatsTool
from .progress import progress_tool
from .bilibili import VideoLookTool, WatchVideoTool, shared_context as shared_videos
from .storage import StorageTool
from .admin_query import AdminQueryTool, NAME as ADMIN_QUERY, is_admin_chat

architecture = ArchitectureTool()
python_tool = PythonTool()
draw = DrawTool()
storage_tool = StorageTool(draw=draw)   # 别叫 storage：会把 tools.storage 子模块名盖掉
gallery = GalleryTool()
style = StyleTool()
recall = RecallTool()
sticker = StickerTool()
remember = RememberTool()
ALL: list = [RuntimeStatsTool(), progress_tool, architecture, python_tool, job_tool, draw, gallery, style, recall, sticker, remember, MoegirlTool(), FetchTool(), SearchTool(),
             WatchVideoTool(), VideoLookTool(), storage_tool, AdminQueryTool()]
runtime.media["sandbox"] = python_tool.resolve
runtime.media["keep"] = storage_tool.resolve
runtime.media["draw"] = draw.resolve
runtime.media["gallery"] = gallery.resolve
runtime.media["sticker"] = sticker.resolve
runtime.context_blocks.append(gallery.recent_context)
runtime.context_blocks.append(context_block)
runtime.context_blocks.append(recall.context)
runtime.context_blocks.append(shared_videos)
runtime.context_blocks.append(sticker.mood_context)
