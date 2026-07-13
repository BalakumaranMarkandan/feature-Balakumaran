import os
import tarfile
import io
import redis

class RemoteCacheService:
    def __init__(self):
        self.enabled = os.environ.get("ENABLE_REMOTE_CACHE", "true").lower() == "true"
        self.redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
        if self.enabled:
            try:
                self.client = redis.Redis(host="localhost", port=6379, db=0, protocol=2)
                # Test connection
                self.client.ping()
            except Exception as e:
                print(f"Warning: Failed to connect to Redis for Remote Cache: {e}")
                self.enabled = False

    def get_cache_key(self, session_id: str, repo_name: str) -> str:
        return f"testex:workspace:{session_id}:{repo_name}"

    def save_workspace(self, session_id: str, repo_name: str, path: str):
        if not self.enabled:
            return
            
        try:
            # Create a tar.gz archive in memory
            mem_file = io.BytesIO()
            with tarfile.open(fileobj=mem_file, mode='w:gz') as tar:
                tar.add(path, arcname=".")
                
            mem_file.seek(0)
            data = mem_file.read()
            
            # Save to redis with a 24-hour expiration
            key = self.get_cache_key(session_id, repo_name)
            self.client.setex(key, 86400, data)
        except Exception as e:
            print(f"Error saving workspace to remote cache: {e}")

    def load_workspace(self, session_id: str, repo_name: str, path: str) -> bool:
        if not self.enabled:
            return False
            
        try:
            key = self.get_cache_key(session_id, repo_name)
            data = self.client.get(key)
            
            if not data:
                return False
                
            # Extract tar.gz archive to path
            mem_file = io.BytesIO(data)
            with tarfile.open(fileobj=mem_file, mode='r:gz') as tar:
                def is_within_directory(directory, target):
                    abs_directory = os.path.abspath(directory)
                    abs_target = os.path.abspath(target)
                    prefix = os.path.commonprefix([abs_directory, abs_target])
                    return prefix == abs_directory

                def safe_extract(tar, path=".", members=None, *, numeric_owner=False):
                    for member in tar.getmembers():
                        member_path = os.path.join(path, member.name)
                        if not is_within_directory(path, member_path):
                            raise Exception("Attempted Path Traversal in Tar File")
                    tar.extractall(path, members, numeric_owner=numeric_owner)

                safe_extract(tar, path)
                
            return True
        except Exception as e:
            print(f"Error loading workspace from remote cache: {e}")
            return False
            
    def clear_workspace(self, session_id: str, repo_name: str):
        if not self.enabled:
            return
        try:
            key = self.get_cache_key(session_id, repo_name)
            self.client.delete(key)
        except Exception as e:
            print(f"Error clearing workspace from remote cache: {e}")

    def save_report(self, session_id: str, repo_name: str, report_type: str, data: dict):
        if not self.enabled:
            return
        try:
            import json
            key = f"testex:report:{session_id}:{repo_name}:{report_type}"
            self.client.setex(key, 86400, json.dumps(data))
        except Exception as e:
            print(f"Error saving report to remote cache: {e}")

    def load_report(self, session_id: str, repo_name: str, report_type: str) -> dict:
        if not self.enabled:
            return None
        try:
            import json
            key = f"testex:report:{session_id}:{repo_name}:{report_type}"
            data = self.client.get(key)
            if data:
                return json.loads(data)
            return None
        except Exception as e:
            print(f"Error loading report from remote cache: {e}")
            return None

remote_cache_service = RemoteCacheService()
