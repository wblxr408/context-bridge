FROM python:3.11-slim AS source
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
RUN git init /src && cd /src && git remote add origin https://github.com/bingreeky/MemEvolve.git && git fetch --depth=1 origin 6035d5659d7a092dbfa6a87b1a32a3cee652ba54 && git checkout FETCH_HEAD -- Flash-Searcher-main/EvolveLab Flash-Searcher-main/FlashOAgents Flash-Searcher-main/storage/tools Flash-Searcher-main/MemEvolve/config.py Flash-Searcher-main/MemEvolve/phases/phase_generator.py Flash-Searcher-main/MemEvolve/phases/memory_creator.py Flash-Searcher-main/MemEvolve/prompts Flash-Searcher-main/MemEvolve/utils/trajectory_tools.py Flash-Searcher-main/LICENSE
RUN printf 'from .tools import Tool\n' > /src/Flash-Searcher-main/FlashOAgents/__init__.py

FROM python:3.11-slim
COPY --from=source /src/Flash-Searcher-main/ /opt/memevolve/
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch && pip install --no-cache-dir sentence-transformers scikit-learn jieba pillow jinja2 rich markdownify requests pyyaml huggingface-hub python-dotenv pandas openai soundfile
ENV HF_HOME=/opt/models PYTHONPATH=/opt/memevolve
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2', cache_folder='/opt/models')"
RUN python -c "from pathlib import Path; from huggingface_hub import snapshot_download; cached=snapshot_download('sentence-transformers/all-MiniLM-L6-v2',cache_dir='/opt/models',local_files_only=True); Path('/opt/models/sentence-transformers_all-MiniLM-L6-v2').symlink_to(cached)"
ENV HF_HUB_CACHE=/opt/models
COPY worker.py /opt/worker.py
ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /tmp
USER 65534:65534
ENTRYPOINT ["python","-u","/opt/worker.py"]
