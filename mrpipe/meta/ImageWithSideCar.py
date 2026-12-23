from mrpipe.meta import LoggerModule
from abc import ABC, abstractmethod
from mrpipe.meta.PathClass import Path
import os
import json

from mrpipe.modalityModules.Modalities import Modalities

logger = LoggerModule.Logger()

class ImageWithSideCar():
    def __init__(self, imagePath: Path, jsonPath: Path, modality:str, shouldExist=False, cleanup=False):
        if isinstance(imagePath, str):
            imagePath = Path(imagePath, shouldExist=shouldExist, cleanup=cleanup)
        if isinstance(jsonPath, str):
            jsonPath = Path(jsonPath, shouldExist=shouldExist, cleanup=cleanup)
        if not isinstance(imagePath, Path) or not isinstance(jsonPath, Path):
            logger.error(f"ImagePath and jsonPath must be of type Path, but are {type(imagePath)} and {type(jsonPath)}")
        self.imagePath = imagePath
        self.jsonPath = jsonPath
        self.modality = modality
        self.attributes = {}
        self.attributesLoaded = False
        self.jsonCorrupted = False
        if self.imagePath is not None and self.jsonPath is not None:
            if os.path.basename(self.imagePath).split(".")[0] != os.path.basename(self.jsonPath).split(".")[0]:
                logger.error("Image name and json name differ, this is an unlikely occursion. Please check whether they truely match. Processing will continue as normal though.")
        else:
                logger.error(f"Image or json is None, this is an unlikely occursion. Please check: {self.imagePath} // {self.jsonPath}")

    def _loadAttributesFromJson(self):
        if self.jsonPath is None:
            logger.error(f"No json path found, returning empty")
            return False
        if not self.jsonPath.exists():
            logger.error(f"Json file does not exist, returning empty")
            return False
        logger.debug("Reading file patterns from json: {}".format(self.jsonPath))
        if len(self.attributes) != 0:
            logger.info(f"Found {len(self.attributes)} file patterns already in class. This will overwrite any existing patterns")
        try:
            with open(self.jsonPath, 'r') as file:
                self.attributes.update(json.load(file))
        except Exception as e:
            logger.error(f"Error while trying to read json file: {e}")
            self.jsonCorrupted = True
            return False
        self.attributesLoaded = True
        return True

    def exists(self):
        return self.imagePath.exists() and self.jsonPath.exists()

    def getAttribute(self, name, suppressWarning=False):
        if not self.attributesLoaded:
            loadingResult = self._loadAttributesFromJson()
            if not loadingResult:
                logger.error(f"Error while trying to read json file. Maybe it does not exist or is not valid json: {self.jsonPath}; Returning None.")
                return None
        if self.jsonCorrupted:
            logger.info(f"Json file is corrupted, returning None.")
            return None
        if name in self.attributes:
            logger.info(f"Found attribute {name} in json file. Value: {self.attributes[name]}")
            return self.attributes[name]
        else:
            if not suppressWarning:
                logger.warning(f"Attribute {name} not found in class. Returning None.")
            return None

    def hasAttribute(self, name):
        if not self.attributesLoaded:
            loadingResult = self._loadAttributesFromJson()
            if not loadingResult:
                logger.error(f"Error while trying to read json file. Maybe it does not exist or is not valid json: {self.jsonPath}; Returning None.")
                return None
        if self.jsonCorrupted:
            logger.info(f"Json file is corrupted, returning None.")
            return None
        if name in self.attributes:
            return True
        return False

    @staticmethod
    def getAttributeFromJson(jsonPath, attributeName):
        if not os.path.exists(jsonPath):
            logger.error(f"Json file does not exist, returning empty")
            return None
        try:
            with open(jsonPath, 'r') as file:
                return json.load(file)[attributeName]
        except Exception as e:
            logger.error(f"Error while trying to read json file: {e}")

    def __str__(self):
        return "\n".join([str(self.imagePath), str(self.jsonPath)])