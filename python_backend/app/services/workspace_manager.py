import os
import tempfile
import shutil
from pathlib import Path
from contextlib import contextmanager
from git import Repo
from app.services.remote_cache_service import remote_cache_service

class WorkspaceManager:
    def __init__(self):
        # We can store leases here if we want to explicitly manage them,
        # but tempfile.TemporaryDirectory handles cleanup on GC.
        pass

    @contextmanager
    def get_workspace(self, session_id: str, repo_name: str, repo_url: str = None, github_token: str = None):
        """
        Creates a temporary workspace for the duration of the context.
        Attempts to load from cache first. If not found and repo_url is provided, fetches it using GitHub API.
        """
        temp_dir_obj = tempfile.TemporaryDirectory(prefix=f"testex_{repo_name}_")
        temp_path = Path(temp_dir_obj.name)
        
        try:
            # 1. Try loading from cache
            loaded = remote_cache_service.load_workspace(session_id, repo_name, str(temp_path))
            
            # 2. If not loaded and we have a url, fetch it via RepositoryAdapter
            if not loaded and repo_url:
                from app.services.repository_adapter import repository_adapter
                
                # Fetch entirely via REST API with filtering (saved to ephemeral temp_path)
                repository_adapter.fetch_and_adapt(repo_url, temp_path, github_token)
                
            yield temp_path
            
        finally:
            # Cleanup temp directory (ephemeral workspace)
            temp_dir_obj.cleanup()
            
    def lease_workspace(self, session_id: str, repo_name: str) -> tempfile.TemporaryDirectory:
        """
        Returns a TemporaryDirectory object that stays alive until explicitly cleaned up
        (or garbage collected). Useful for long-running background processes.
        """
        temp_dir_obj = tempfile.TemporaryDirectory(prefix=f"testex_{repo_name}_")
        temp_path = Path(temp_dir_obj.name)
        
        # Load from cache
        remote_cache_service.load_workspace(session_id, repo_name, str(temp_path))
        
        return temp_dir_obj

workspace_manager = WorkspaceManager()
