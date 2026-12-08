import mlflow
import logging
import os

from common.abstractmodel import DBModel
from common.utils import series_to_nifti

logger = logging.getLogger(__name__)

class DBVISTA3DModel(DBModel):
    """
    VISTA3D Model for MONAI Label compatible with Databricks' serving endpoint.
    """

    IGNORE_PROMPT = set(
        [
            2,   # kidney
            16,  # prostate or uterus
            18,  # rectum
            20,  # lung
            21,  # bone
            129, # kidney mass
            130, # liver tumor
            131, # vertebrae L6
            132  # airway
        ]
    )  
    EVERYTHING_PROMPT = list(set([i + 1 for i in range(133)]) - IGNORE_PROMPT)

    def __init__(self, volumes_compatible=False):
        super().__init__(volumes_compatible=volumes_compatible)
    
    def load_context(self, context=None):
        import json
        import sys
        from monai import bundle

        self.module_path = os.path.dirname(os.path.abspath(__file__))
        sys.path.append(self.module_path)

        self.model_name = "vista3d"

        label_dict_path = f"{self.module_path}/vista3d_bundle/data/jsons/label_dict.json"
        label_ignore_dict_path = f"{self.module_path}/vista3d_bundle/data/jsons/label_ignore_dict.json"
        label_dict = json.load(open(label_dict_path))
        label_ignore_dict = json.load(open(label_ignore_dict_path))

        combined_dict = {**label_dict, **label_ignore_dict}
        sorted_combined_dict = dict(sorted(combined_dict.items(), key=lambda item: item[1]))
        self.labels = json.dumps(sorted_combined_dict)
        self.label_dict = {v: k for k, v in label_dict.items()}

        self.conf_file = f"{self.module_path}/vista3d_bundle/configs/infer.yaml"

        parser = bundle.ConfigParser()
        parser.read_config(self.conf_file)

        # The weights ship inside the registered model (artifact "vista3d_model").
        # Link them where infer.yaml expects them: <bundle_root>/model.pt.
        infer_conf = parser.get_parsed_content("infer")
        ckpt_name = infer_conf["ckpt_name"]
        os.makedirs(infer_conf["output_path"], exist_ok=True)
        artifacts = getattr(context, "artifacts", None) or {}
        if "vista3d_model" in artifacts:
            if os.path.lexists(ckpt_name):
                os.remove(ckpt_name)
            os.symlink(artifacts["vista3d_model"], ckpt_name)
            self.logger.warning(f"VISTA3D - using model weights from the registered model")
        else:
            # Local testing without a logged model: download the pinned, hash-checked bundle
            from common.utils import download_vista3d_weights
            download_vista3d_weights(os.path.dirname(ckpt_name))
            self.logger.warning(f"VISTA3D - downloaded pinned model weights")

        self.output_path = infer_conf["output_path"]

        super().load_context(context)

    def override_model_info(self, monailabel_info):
        monailabel_info['models'][self.model_name] = monailabel_info['models']['segmentation']
        del monailabel_info['models']['segmentation']
    
    def security_path_check(self, file_path):
        if not file_path.startswith("/tmp/vista/bundles/vista3d/models/prediction/") or ".." in file_path:
            raise Exception("Invalid file path", file_path)

    @mlflow.trace(span_type="MONAI")
    def model_infer(self, datastore, series_uid, label_prompt=None, points=None, point_labels=None, torch_device=None, file_ext=".nii.gz"):
        from vista3d_bundle.scripts.infer import InferClass

        series_dir = datastore.get_image_uri(series_uid)

        vista3d_model = InferClass(self.conf_file, torch_device=torch_device, file_ext=file_ext)
        pred = vista3d_model.infer(series_dir, label_prompt=label_prompt, point=points, point_label=point_labels, save_mask=True, output_dir=self.output_path, label_info=self.label_dict)

        self.logger.warning(f"Inference completed on image: {series_dir}")

        out_seg_path = pred.meta['saved_to']
        return series_dir, out_seg_path
