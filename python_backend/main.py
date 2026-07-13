from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.routers import api
from app.routers import api_keys

app = FastAPI(title="Assistant API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

import uuid
from starlette.middleware.base import BaseHTTPMiddleware
from fastapi import Request

class SessionMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        session_id = request.cookies.get("testex_session")
        if not session_id:
            session_id = str(uuid.uuid4())
        
        request.state.session_id = session_id
        response = await call_next(request)
        
        if not request.cookies.get("testex_session"):
            response.set_cookie(key="testex_session", value=session_id, httponly=True)
            
        return response

app.add_middleware(SessionMiddleware)

app.include_router(api.router, prefix="/api")
app.include_router(api_keys.router)

from app.services.rag_service import rag_service
import asyncio

@app.on_event("startup")
async def startup_event():
    asyncio.create_task(asyncio.to_thread(rag_service.initialize_rag))

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
