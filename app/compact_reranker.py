"""BGE inference with explicitly shared, read-only mapped initializer buffers."""
from pathlib import Path
import json
import winreg
import numpy as np
import onnxruntime as ort
from fastembed.common.preprocessor_utils import load_tokenizer
from fastembed.common.utils import iter_batch


class MappedSession:
    def __init__(self,model_dir,threads=1,prepack=False):
        model_dir=Path(model_dir)
        options=ort.SessionOptions()
        try:
            runtime=json.loads((model_dir/'runtime.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            runtime={}
        if runtime.get('offline_optimized'):
            if runtime.get('onnxruntime_version')!=ort.__version__ or runtime.get('provider')!='CPUExecutionProvider':
                raise RuntimeError('Offline model requires regeneration for the current ONNX Runtime/provider')
            if runtime.get('prepacked'):
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as cpu_key:
                    processor=winreg.QueryValueEx(cpu_key,'Identifier')[0]
                if runtime.get('processor_identifier')!=processor:
                    raise RuntimeError('Prepacked model requires regeneration for the current CPU')
            options.graph_optimization_level=ort.GraphOptimizationLevel.ORT_DISABLE_ALL
        # Caller chooses a small fixed pool inside the shared Job CPU budget.
        options.intra_op_num_threads=threads
        options.inter_op_num_threads=1
        options.enable_cpu_mem_arena=False
        options.add_session_config_entry('session.disable_prepacking','0' if prepack else '1')
        options.add_session_config_entry('session.intra_op.allow_spinning','0')
        options.add_session_config_entry('session.inter_op.allow_spinning','0')
        self._buffers=[]
        # Native external-data loading also imports the serialized packed buffers.
        # AddInitializer bypasses that path, so retain it only for unpacked models.
        weights=[] if runtime.get('prepacked') else json.loads((model_dir/'weights.json').read_text(encoding='utf-8'))
        for weight in weights:
            path=(model_dir/'onnx'/weight['file']).resolve()
            if not path.is_relative_to(model_dir.resolve()):raise ValueError('Weight path escapes model directory')
            array=np.memmap(path,mode='r',dtype=weight['dtype'],shape=tuple(weight['shape']),offset=weight['offset'])
            value=ort.OrtValue.ortvalue_from_numpy(array)
            self._buffers.append((array,value))
            options.add_initializer(weight['name'],value)
        try:
            self.model=ort.InferenceSession(str(model_dir/'onnx/model.onnx'),sess_options=options,
                                            providers=['CPUExecutionProvider'],enable_fallback=0)
        except Exception as exc:
            raise RuntimeError('Mapped model session initialization failed: '+str(exc)) from exc
        self.input_names={node.name for node in self.model.get_inputs()}

    def __del__(self):
        # Borrowed initializers must outlive both session and its SessionOptions.
        self.model=None
        self._buffers=[]


class CompactReranker(MappedSession):
    def __init__(self,model_dir):
        self.tokenizer,_=load_tokenizer(model_dir=Path(model_dir))
        super().__init__(model_dir,threads=2,prepack=True)

    def rerank(self, query, documents, batch_size=2, **kwargs):
        # A single pair avoids padding and frees activation memory for reusable
        # packed weights. Encode once and return scores in the original order.
        for batch in iter_batch(documents,1):
            encoded=self.tokenizer.encode_batch([(query,doc) for doc in batch])
            inputs={'input_ids':np.array([item.ids for item in encoded],dtype=np.int64)}
            if 'attention_mask' in self.input_names:
                inputs['attention_mask']=np.array([item.attention_mask for item in encoded],dtype=np.int64)
            if 'token_type_ids' in self.input_names:
                inputs['token_type_ids']=np.array([item.type_ids for item in encoded],dtype=np.int64)
            yield from map(float,self.model.run(None,inputs)[0][:,0])


class CompactEmbedding(MappedSession):
    def __init__(self,model_name,model_dir,cache):
        from fastembed import TextEmbedding
        self.backend=TextEmbedding(model_name,cache_dir=cache,specific_model_path=str(model_dir),
            local_files_only=True,lazy_load=True,threads=2,providers=['CPUExecutionProvider'],enable_cpu_mem_arena=False)
        super().__init__(model_dir)
        self.backend.model.model=self.model
        self.backend.model.tokenizer,self.backend.model.special_token_to_id=load_tokenizer(model_dir=Path(model_dir))

    def embed(self,texts,batch_size=2):
        yield from self.backend.embed(texts,batch_size=min(2,batch_size))

    def __del__(self):
        self.backend=None
        super().__del__()

