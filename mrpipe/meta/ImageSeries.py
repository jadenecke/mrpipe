import glob
import itertools
import os
from typing import List
import subprocess, json, tempfile
import matplotlib
import matplotlib.colors as colors
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib import animation
from matplotlib.lines import Line2D
from numpy import cross

from mrpipe.Helper import Helper
from mrpipe.meta import LoggerModule
from mrpipe.meta.ImageWithSideCar import ImageWithSideCar
from mrpipe.meta.PathClass import Path

matplotlib.use("Agg")

logger = LoggerModule.Logger()

class MEGRE():
    def __init__(self, inputDirectory: Path = None, magnitudePaths: List[Path] = None, phasePaths: List[Path] = None,
                 magnitudeJsonPaths: List[Path] = None, phaseJsonPaths: List[Path] = None, echoNumber: int = None,
                 echoTimes: List[float] = None, faultyMEGRESessions: Path = None,
                 realPaths: List[Path] = None, imaginaryPaths: List[Path] = None,
                 realJsonPaths: List[Path] = None, imaginaryJsonPaths: List[Path] = None):

        self.echoNumber = None
        self.echoTimes = None
        self.magnitude = []
        self.phase = []
        self.real = []
        self.imaginary = []
        self.inputDirectory = inputDirectory
        self.faultyMEGRESessions = faultyMEGRESessions
        self._realPaths = realPaths
        self._imaginaryPaths = imaginaryPaths
        self._realJsonPaths = realJsonPaths
        self._imaginaryJsonPaths = imaginaryJsonPaths
        self.useRealImaginary = False

        if self.inputDirectory is not None:
            niftiFiles = glob.glob(str(self.inputDirectory.join("*.nii*")))
            jsonFiles = glob.glob(str(self.inputDirectory.join("*.json")))
            realNiftis, imaginaryNiftis, niftiFiles = self._split_real_imaginary(niftiFiles)
            realJsons, imaginaryJsons, jsonFiles = self._split_real_imaginary(jsonFiles)
            hasRealImaginary = len(realNiftis) > 0 and len(imaginaryNiftis) > 0


            if len(niftiFiles) <= 1  and not hasRealImaginary:
                logger.error("No nifti files found. Will not proceed. Directory of files: " + str(self.inputDirectory))
                with open(self.faultyMEGRESessions, "a") as f:
                    f.write(str(self.inputDirectory) + ", No nifti files found." + "\n")
                #TODO maybe solve this more gracefully: if file is not found config exits, but realy the processing module should get removed with an error from the session.
                #sys.exit(1)
                return
            if hasRealImaginary:
                logger.debug(f"Real/imaginary files found next to magnitude/phase files in {self.inputDirectory}. Using real/imaginary.")
                self.useRealImaginary = self.identify_real_imaginary(realNiftis, imaginaryNiftis, realJsons, imaginaryJsons)
            if not self.useRealImaginary:
                logger.debug(f"MEGRE: Using magnitude/phase.")
                self._magnitudePaths, self._phasePaths = Helper.separate_files(niftiFiles, ["ph", "pha", "phase"], ensureEqual=True)
                self._magnitudeJsonPaths, self._phaseJsonPaths = Helper.separate_files(jsonFiles, ["ph", "pha", "phase"], ensureEqual=True)
                # bring image and json paths in the same order:
                self._magnitudePaths, self._magnitudeJsonPaths = Helper.match_lists(self._magnitudePaths, self._magnitudeJsonPaths)
                self._phasePaths, self._phaseJsonPaths = Helper.match_lists(self._phasePaths, self._phaseJsonPaths)

        else:
            self._magnitudePaths = magnitudePaths
            self._phasePaths = phasePaths
            self._magnitudeJsonPaths = magnitudeJsonPaths
            self._phaseJsonPaths = phaseJsonPaths

        if self._magnitudeJsonPaths is not None and self._phaseJsonPaths is not None:
            logger.debug("Taking MEGRE information from nifti files and json sidecars")
            if not len(self._magnitudePaths) == len(self._phasePaths) == len(self._magnitudeJsonPaths) == len(self._phaseJsonPaths):
                logger.error(f"File number of magnitude and phase and json files do not match: {self._magnitudePaths}, {self._phasePaths}, {self._magnitudeJsonPaths}, {self._phaseJsonPaths}")
                with open(self.faultyMEGRESessions, "a") as f:
                    f.write(str(self.inputDirectory) + ", File number of magnitude and phase and json files do not match." + "\n")
                self._magnitudePaths = self._magnitudeJsonPaths = self._phasePaths = self._phaseJsonPaths = None
                return
            self.magnitude: List[ImageWithSideCar] = [ImageWithSideCar(imagePath=fp, jsonPath=jp, modality="megre") for fp, jp in zip(self._magnitudePaths, self._magnitudeJsonPaths)]
            self.phase: List[ImageWithSideCar] = [ImageWithSideCar(imagePath=fp, jsonPath=jp, modality="megre") for fp, jp in zip(self._phasePaths, self._phaseJsonPaths)]
            self.echoNumber = len(self.magnitude)
            self.echoTimes = [mag.getAttribute("EchoTime") for mag in self.magnitude]
            if self.echoNumber is None or self.echoTimes is None:
                logger.error(f"No Echo Number and Echo times for the given magnitude and phase images. This is to few information to work with.")
                logger.error(f"Echo Times: {self.echoTimes}, Echo Number: {self.echoNumber}")
                logger.error(f"Magnitude: {[str(m) + "\n" for m in self.magnitude]}")
                logger.error(f"Phase: {[str(p) + "\n" for p in self.phase]}")
                with open(self.faultyMEGRESessions, "a") as f:
                    f.write(str(self.inputDirectory) + ", No Echo Number and Echo times for the given magnitude and phase images. This is to few information to work with." + "\n")
                self._magnitudePaths = self._magnitudeJsonPaths = self._phasePaths = self._phaseJsonPaths = None
                return
            # sort them by echo times
            self.sort_by_echoTimes() #only required if echo times are picked up by json files and from directory
        elif self.useRealImaginary:
            logger.debug("Taking MEGRE information from real/imag nifti files and json sidecars")
            if not len(self._realPaths) == len(self._imaginaryPaths) == len(self._realJsonPaths) == len(self._imaginaryJsonPaths):
                logger.error(
                    f"File number of real and imaginary and json files do not match: {self._realPaths}, {self._imaginaryPaths}, {self._realJsonPaths}, {self._imaginaryJsonPaths}")
                with open(self.faultyMEGRESessions, "a") as f:
                    f.write(str(self.inputDirectory) + ", File number of real and imaginary and json files do not match." + "\n")
                self._realPaths = self._realJsonPaths = self._imaginaryPaths = self._imaginaryJsonPaths = None
                return
            self.real: List[ImageWithSideCar] = [ImageWithSideCar(imagePath=fp, jsonPath=jp, modality="megre") for fp, jp in zip(self._realPaths, self._realJsonPaths)]
            self.imaginary: List[ImageWithSideCar] = [ImageWithSideCar(imagePath=fp, jsonPath=jp, modality="megre") for fp, jp in zip(self._imaginaryPaths, self._imaginaryJsonPaths)]
            self.echoNumber = len(self.real)
            self.echoTimes = [real.getAttribute("EchoTime") for real in self.real]
            if self.echoNumber is None or self.echoTimes is None:
                logger.error(f"No Echo Number and Echo times for the given real and imaginary images. This is to few information to work with.")
                logger.error(f"Echo Times: {self.echoTimes}, Echo Number: {self.echoNumber}")
                logger.error(f"Magnitude: {[str(re) + "\n" for re in self.real]}")
                logger.error(f"Phase: {[str(im) + "\n" for im in self.imaginary]}")
                with open(self.faultyMEGRESessions, "a") as f:
                    f.write(str(self.inputDirectory) + ", No Echo Number and Echo times for the given real and imaginary images. This is to few information to work with." + "\n")
                self._realPaths = self._realJsonPaths = self._imaginaryPaths = self._imaginaryJsonPaths = None
                return
            # sort them by echo times
            self.sort_by_echoTimes()  # only required if echo times are picked up by json files and from directory
        else:
            if self.inputDirectory is not None:
                # TODO: This setup will lead to unwanted side effects if the image paths are determined automatically from an input directory, but json Paths are none (because none present), then the images will be unordered and not match the echo timings
                logger.error(f"Echo times could not be determined from the json files in this input directory: {self.inputDirectory}. This will highly likely cause errors because the image files were automatically determined and can not be brought in the correct order. This session will be removed.")
                with open(self.faultyMEGRESessions, "a") as f:
                    f.write(str(self.inputDirectory) + ", Echo times could not be determined from the json files" + "\n")
                self._magnitudePaths = self._magnitudeJsonPaths = self._phasePaths = self._phaseJsonPaths = None
            logger.debug("Taking MEGRE information from nifti files and utilizing general echo number and time information")
            if echoNumber is None or echoTimes is None:
                logger.error(f"No Echo Number and Echo times for the given magnitude and phase images. This is to few information to work with. Magnitude file: {self._magnitudePaths}")
                with open(self.faultyMEGRESessions, "a") as f:
                    f.write(str(self.inputDirectory) + ", No Echo Number and Echo times for the given magnitude and phase images." + "\n")
                self._magnitudePaths = self._magnitudeJsonPaths = self._phasePaths = self._phaseJsonPaths = None

            #TODO Fix this: just assume that jsons must be present. Otherwise instruct user to create jsons files with necessary information.
            self.echoNumber = echoNumber
            self.echoTimes = echoTimes

        logger.debug(f"Identified: {self}")

    def get_magnitude_paths(self):
        return [mag.imagePath for mag in self.magnitude]

    def get_phase_paths(self):
        return [pha.imagePath for pha in self.phase]

    def get_real_paths(self):
        return [real.imagePath for real in self.real]

    def get_imaginary_paths(self):
        return [imaginary.imagePath for imaginary in self.imaginary]

    def get_file_paths(self):
        if self.useRealImaginary:
            return [self.get_real_paths(), self.get_imaginary_paths()]
        else:
            return [self.get_magnitude_paths(), self.get_phase_paths()]

    def get_generic_attribute(self, attribute_name: str):
        if self.useRealImaginary:
            return self.real[0].getAttribute(attribute_name)
        else:
            return self.magnitude[0].getAttribute(attribute_name)

    @staticmethod
    def _split_real_imaginary(files: List[str]):
        """Splits a list of nifti/json files into (real, imaginary, other) based on a _real / _imaginary file name suffix,
        e.g. sub-01_echo-1_real.nii.gz or sub-01_echo-1_imaginary.json. Real and imaginary lists are returned sorted."""
        real, imaginary, other = [], [], []
        for file in files:
            stem = str(file)
            for extension in (".nii.gz", ".nii", ".json"):
                if stem.endswith(extension):
                    stem = stem[:-len(extension)]
                    break
            if stem.endswith("_real"):
                real.append(file)
            elif stem.endswith("_imaginary"):
                imaginary.append(file)
            else:
                other.append(file)
        return sorted(real), sorted(imaginary), other

    def identify_real_imaginary(self, realNiftis, imaginaryNiftis, realJsons, imaginaryJsons):
        logger.info(f"No magnitude/phase nifti files but real/imaginary nifti files found in {self.inputDirectory}. They will be converted to magnitude/phase.")
        self._realPaths, self._imaginaryPaths = realNiftis, imaginaryNiftis
        self._realJsonPaths, self._imaginaryJsonPaths = realJsons, imaginaryJsons
        # bring image and json paths in the same order:
        self._realPaths, self._realJsonPaths = Helper.match_lists(self._realPaths, self._realJsonPaths)
        self._imaginaryPaths, self._imaginaryJsonPaths = Helper.match_lists(self._imaginaryPaths, self._imaginaryJsonPaths)
        self._magnitudePaths = self._phasePaths = self._magnitudeJsonPaths = self._phaseJsonPaths = None
        if not len(self._realPaths) == len(self._imaginaryPaths) == len(self._realJsonPaths) == len(self._imaginaryJsonPaths):
            logger.error(
                f"File number of real and imaginary and json files do not match: {self._realPaths}, {self._imaginaryPaths}, {self._realJsonPaths}, {self._imaginaryJsonPaths}")
            with open(self.faultyMEGRESessions, "a") as f:
                f.write(str(self.inputDirectory) + ", File number of real and imaginary and json files do not match." + "\n")
            self._realPaths = self._realJsonPaths = self._imaginaryPaths = self._imaginaryJsonPaths = None
            return False
        return True


    def get_b0_directions(self):
        resList = []
        magReal = self.magnitude if not self.useRealImaginary else self.real
        for mr in magReal:
            ori = mr.getAttribute("ImageOrientationPatientDICOM")
            Xz = ori[2]
            Yz = ori[5]
            Zxyz = cross(ori[0:3], ori[3:6])
            Zz = Zxyz[2]
            resList.append([-Xz, -Yz, Zz])
        for i in range(1, len(resList)):
            eps = 0.000001
            if sum([abs(a_i - b_i) for a_i, b_i in zip(resList[0], resList[i])]) > eps:
                logger.error(
                    f"Different b0 field directions from different echos for, returning None and failing for the session: {self.inputDirectory }")
        logger.info(f"Calculated B0 field direction of image based on ImageOrientationPatientDICOM: {resList[0]}")
        return resList[0]

    def validate(self) -> bool:
        if self.echoNumber is None or self.echoTimes is None:
            return False
        if self.useRealImaginary:
            if self.real is None or self.imaginary is None:
                return False
            if len(self.real) <= 2 | len(self.imaginary) <= 2:
                logger.warning("Number of real/imaginary images must be greater than 2")
                return False
            if len(self.imaginary) < 2:
                return False
            if not len(self.real) == len(self.imaginary) == len(self.echoTimes):
                logger.warning(
                    f"Number of real/imaginary/echo-times must all be the same. Real: {len(self.real)}, Imaginary: {len(self.imaginary)}, Echo Times: {len(self.echoTimes)}")
                return False
        else:
            if self.magnitude is None or self.phase is None:
                return False
            if len(self.magnitude) <= 2 | len(self.phase) <= 2:
                logger.warning("Number of magnitude/phase images must be greater than 2")
                return False
            if len(self.echoTimes) < 2:
                return False
            if not len(self.magnitude) == len(self.phase) == len(self.echoTimes):
                logger.warning(f"Number of magnitude/phase/echo-times must all be the same. Magnitude: {len(self.magnitude)}, Phase: {len(self.phase)}, Echo Times: {len(self.echoTimes)}")
                return False
        return True

    def sort_by_echoTimes(self):
        magReal = self.magnitude if not self.useRealImaginary else self.real
        phaImag = self.phase if not self.useRealImaginary else self.imaginary
        magRealEchoTimes = [el.getAttribute("EchoTime") for el in magReal]
        phaImagEchoTimes = [el.getAttribute("EchoTime") for el in phaImag]
        #Error check if Echo times are missing:
        if any([mre is None for mre in magRealEchoTimes]) or any([pie is None for pie in phaImagEchoTimes]):
            logger.error(f"Found no magnitude/phase/real/imaginary echo times for {magRealEchoTimes}/{[mr.imagePath for mr in magReal]} and {phaImagEchoTimes}/{[pi.imagePath for pi in phaImag]} for sorting. This may result in errors later on.")
            with open(self.faultyMEGRESessions, "a") as f:
                f.write(str(self.inputDirectory) + ", Found no/not enough magnitude/phase/real/imaginary echo times for the data." + "\n")
            return None
        # Combine the lists into a list of tuples
        combinedMagReal = list(zip(magReal, magRealEchoTimes))
        combinedPhaImag = list(zip(phaImag, phaImagEchoTimes))
        # Sort the combined list based on the echoTimes values
        combinedMagReal.sort(key=lambda x: x[1])
        combinedPhaImag.sort(key=lambda x: x[1])
        logger.debug(f"Sorting by Echo. \nResult Magnitude/Real: {combinedMagReal}, \nResult Phase/Imaginary: {combinedPhaImag}")
        # Unzip the sorted combined list back into individual lists
        if self.useRealImaginary:
            self.real, self.echoTimes = zip(*combinedMagReal)
            self.imaginary, echoPhaImag = zip(*combinedPhaImag)
        else:
            self.magnitude, self.echoTimes = zip(*combinedMagReal)
            self.phase, echoPhaImag = zip(*combinedPhaImag)
        if not echoPhaImag == self.echoTimes:
            logger.error(f"Echo times of magnitude/real and phase/image images are not equal. Magnitude: {[el[0] for el in combinedMagReal]}, Phase: {[el[0] for el in combinedPhaImag]}")
            self.echoNumber = None
            self.echoTimes = None
            self.magnitude = []
            self.phase = []
            self.real = []
            self.imaginary = []
            with open(self.faultyMEGRESessions, "a") as f:
                f.write(str(self.inputDirectory) + ", Echo times differ between magnitude/real and phase/imaginary data." + "\n")
            return None

    def __str__(self):
        if self.useRealImaginary:
            return f"MEGRE seqeuence: Echo Number: {self.echoNumber} ({self.echoTimes})\nReal:\n{[str(re) for re in self.real]}\nPhase:\n{[str(im) for im in self.imaginary]}"
        else:
            return f"MEGRE seqeuence: Echo Number: {self.echoNumber} ({self.echoTimes})\nMagnitude:\n{[str(m) for m in self.magnitude]}\nPhase:\n{[str(p) for p in self.phase]}"
    
class DWI():
    bavl_rounding_warning_thrown = False
    bval_tol = 20
    def __init__(self, inputDirectory: Path = None, images4d_filepaths: List[Path] = None, sidecar_filepaths: List[Path] = None,
                 bval_filepaths: List[Path] = None, bvec_filepaths: List[Path] = None,  faultyDWISessions: Path = None,
                 onlyWithReversePhaseEncoding: bool = True, onlyMultiShell: bool = False, bval_tol: int = 20, non_gaussian_cutoff: int = 1500, minDirections=18):
        # individual inputs will take precedence over inputDirectory

        #processing args:
        self.non_gaussian_cutoff = non_gaussian_cutoff
        self.minDirections = minDirections
        self.faultyDWISessions = faultyDWISessions
        self.inputDirectory = inputDirectory
        self.onlyMultiShell = onlyMultiShell

        #File Paths
        self.image: ImageWithSideCar = None
        self.bval: Path = None
        self.bvec: Path = None
        self.image_reverse: ImageWithSideCar = None
        self.bval_reverse: Path = None
        self.bvec_reverse: Path = None

        #Attributes of main Image
        self.bvec_mat = None
        self.diffShemeExact = None
        self.diffShemeRounded = None
        self.image_encoding_direction = None
        self.is_shelled = None
        self.is_multishell = None
        self.is_fullshell = None
        self.contains_b0 = None
        self.is_non_gaussian = None
        self.nb0s = None
        self.report = None
        self.TotalReadoutTime = None

        #atributes of reverse encoded Image
        self.bvec_mat_reverse = None
        self.diffShemeExact_reverse = None
        self.diffShemeRounded_reverse = None
        self.image_encoding_direction_reverse = None
        self.is_fullshell_reverse = None
        self.contains_b0_reverse = None
        self.is_non_gaussian_reverse = None
        self.nb0s_reverse = None
        self.report_reverse = None
        self.TotalReadoutTime_reverse = None

        if inputDirectory is not None:
            potential_images4d_filepaths = list(glob.glob(str(self.inputDirectory.join("*.nii*"))))
            potential_sidecar_filepaths = list(glob.glob(str(self.inputDirectory.join("*.json"))))
            potential_bval_filepaths = list(glob.glob(str(self.inputDirectory.join("*.bval"))))
            potential_bvec_filepaths = list(glob.glob(str(self.inputDirectory.join("*.bvec"))))

            if len(potential_images4d_filepaths) < 1:
                logger.error("No nifti files found. Will not proceed. Directory of files: " + str(self.inputDirectory))
                if self.faultyDWISessions is not None:
                    with open(self.faultyDWISessions, "a") as f:
                        f.write(str(self.inputDirectory) + ", No valid input files, i.e. Zero 4D images found." + "\n")

                # TODO maybe solve this more gracefully: if file is not found config exits, but realy the processing module should get removed with an error from the session: see whether return did the trick.
                #sys.exit(1)
                return
            # [logger.error(x) for x in [potential_images4d_filepaths, potential_sidecar_filepaths, potential_bval_filepaths, potential_bvec_filepaths]]
            potential_images4d_filepaths, potential_sidecar_filepaths, potential_bval_filepaths, potential_bvec_filepaths = Helper.match_lists_multi(potential_images4d_filepaths,
                                     potential_sidecar_filepaths,
                                     potential_bval_filepaths,
                                     potential_bvec_filepaths)

            if not all([bool(potential_images4d_filepaths), bool(potential_sidecar_filepaths), bool(potential_bval_filepaths), bool(potential_bvec_filepaths)]):
                logger.error("No matching imaging set found. Will not proceed. Directory of files: " + str(self.inputDirectory))
                if self.faultyDWISessions is not None:
                    with open(self.faultyDWISessions, "a") as f:
                        f.write(str(self.inputDirectory) + ", incomplete scan data: No matching imaging set found (nifti, json, bval, bvec)" + "\n")
                # TODO maybe solve this more gracefully: if file is not found config exits, but realy the processing module should get removed with an error from the session: see whether return did the trick.
                # sys.exit(1)
                return

            if images4d_filepaths is None:
                images4d_filepaths = potential_images4d_filepaths
            if sidecar_filepaths is None:
                sidecar_filepaths = potential_sidecar_filepaths
            if bval_filepaths is None:
                bval_filepaths = potential_bval_filepaths
            if bvec_filepaths is None:
                bvec_filepaths = potential_bvec_filepaths

        bvalShemesRounded = [
            bvalsRounded
            for fp in bval_filepaths
            for _, bvalsRounded in [DWI.read_bvals(fp)]
        ]
        SeriesDescription_names = [
            (
                    ImageWithSideCar.getAttributeFromJson(json_path, "SeriesDescription")
                    or ImageWithSideCar.getAttributeFromJson(json_path, "ProtocolName")
                    or None
            )
            for json_path in sidecar_filepaths
        ]

        #sort out invalid bval schemas, e.g. ADNIs advanced 0 / 1300 additional scans:
        hasB1000 = [1000 in bvalShemeRounded or len(bvalShemeRounded) < self.minDirections for bvalShemeRounded in bvalShemesRounded]
        #TODO: This is a somewhat crude heuristic which will fail for scans which are scanned fully in bot directions, but should work for now for protocols which only scan a few b0 and bX in the reverse phase encoding direction.
        if not any(hasB1000):
            logger.error(f"Found {len(hasB1000)} DWI scans but none of those include b1000 shells. This pipeline is not designed to handle these DWI protocols. Input directory: {inputDirectory}")
            logger.info(f"{hasB1000}")
            logger.info(f"{bvalShemesRounded}")
            self.removeData()
            return

        images4d_filepaths = list(itertools.compress(images4d_filepaths, hasB1000))
        sidecar_filepaths = list(itertools.compress(sidecar_filepaths, hasB1000))
        bval_filepaths = list(itertools.compress(bval_filepaths, hasB1000))
        bvec_filepaths = list(itertools.compress(bvec_filepaths, hasB1000))

        # remove duplicated scan files, that exist because the scanner outputs two sequences of the same scan (e.g. pre-registered volumes):
        # seen = set()
        # isNotDuplicated = []
        # for name, lst in zip(bvalShemesRounded, SeriesDescription_names):
        #     t = tuple(lst)
        #     if t not in seen:
        #         seen.add(t)
        #         isNotDuplicated.append(True)
        #     else:
        #         isNotDuplicated.append(False)

        seen = {}
        isNotDuplicated = []

        for bvals, desc in zip(bvalShemesRounded, SeriesDescription_names):
            key = tuple(bvals)
            if desc:
                has_reg = "reg" in desc.lower()
            else:
                has_reg = False

            if key not in seen:
                # First time we see this key → store index + reg-flag
                seen[key] = {"first_idx": len(isNotDuplicated), "first_has_reg": has_reg}
                isNotDuplicated.append(True)  # tentatively True
            else:
                # Duplicate found
                first_idx = seen[key]["first_idx"]
                first_has_reg = seen[key]["first_has_reg"]

                if has_reg and not first_has_reg:
                    # Current is Reg → mark current False, keep first True
                    isNotDuplicated.append(False)

                elif not has_reg and first_has_reg:
                    # First was Reg, current is not → flip the first to False, current True
                    isNotDuplicated[first_idx] = False
                    isNotDuplicated.append(True)

                    # Update stored info
                    seen[key]["first_idx"] = len(isNotDuplicated) - 1
                    seen[key]["first_has_reg"] = False

                else:
                    # Both Reg or both non‑Reg → normal duplicate rule
                    isNotDuplicated.append(False)

        images4d_filepaths = list(itertools.compress(images4d_filepaths, isNotDuplicated))
        sidecar_filepaths = list(itertools.compress(sidecar_filepaths, isNotDuplicated))
        bval_filepaths = list(itertools.compress(bval_filepaths, isNotDuplicated))
        bvec_filepaths = list(itertools.compress(bvec_filepaths, isNotDuplicated))

        # check if all lists ar either of length 1 or 2 (if onlyWithReversePhaseEncoding is True) and if not raise error
        if all(bool(x) and len(x) in [1] for x in [images4d_filepaths, sidecar_filepaths, bval_filepaths, bvec_filepaths]):
            logger.debug("Only one image per volume, no reverse phase encoding")
            if onlyWithReversePhaseEncoding:
                logger.error("Only one image per volume, but onlyWithReversePhaseEncoding is True. This is not allowed, will skip this session.")
                if self.faultyDWISessions is not None:
                    with open(self.faultyDWISessions, "a") as f:
                        f.write(str(inputDirectory) + ", no reverse phase encoding" + "\n")
                return

            self.image = ImageWithSideCar(imagePath=images4d_filepaths[0], jsonPath=sidecar_filepaths[0], modality="dwi")
            self.bval = Path(bval_filepaths[0], shouldExist=True)
            self.bvec = Path(bvec_filepaths[0], shouldExist=True)
            self.image_reverse = None
            self.bval_reverse = None
            self.bvec_reverse = None

        elif all(bool(x) and len(x) in [2] for x in [images4d_filepaths, sidecar_filepaths, bval_filepaths, bvec_filepaths]):
            logger.debug("Two images per volume, with reverse phase encoding")

            l0 = sum([len(line.split(" ")) for line in open(bval_filepaths[0])])
            l1 = sum([len(line.split(" ")) for line in open(bval_filepaths[1])])
            if l0 > l1:
                self.image = ImageWithSideCar(imagePath=images4d_filepaths[0], jsonPath=sidecar_filepaths[0], modality="dwi")
                self.bval = Path(bval_filepaths[0], shouldExist=True)
                self.bvec = Path(bvec_filepaths[0], shouldExist=True)
                self.image_reverse = ImageWithSideCar(imagePath=images4d_filepaths[1], jsonPath=sidecar_filepaths[1], modality="dwi")
                self.bval_reverse = Path(bval_filepaths[1], shouldExist=True)
                self.bvec_reverse = Path(bvec_filepaths[1], shouldExist=True)
            elif l1 > l0:
                self.image = ImageWithSideCar(imagePath=images4d_filepaths[1], jsonPath=sidecar_filepaths[1], modality="dwi")
                self.bval = Path(bval_filepaths[1], shouldExist=True)
                self.bvec = Path(bvec_filepaths[1], shouldExist=True)
                self.image_reverse = ImageWithSideCar(imagePath=images4d_filepaths[0], jsonPath=sidecar_filepaths[0], modality="dwi")
                self.bval_reverse = Path(bval_filepaths[0], shouldExist=True)
                self.bvec_reverse = Path(bvec_filepaths[0], shouldExist=True)
            else:
                logger.error("Both bval files have the same number of lines. This is not allowed, will skip this session. IGNORING SESSION!")
                if self.faultyDWISessions is not None:
                    with open(self.faultyDWISessions, "a") as f:
                        f.write(str(self.inputDirectory) + ", duplicated scan data, or odd protocol (supposedly same number of bvals scanned in AP and PA)" + "\n")
                self.removeData()
                return
            if DWI.phaseEncodingDirectionWithNameRecovery(self.image) == DWI.phaseEncodingDirectionWithNameRecovery(self.image_reverse):
                logger.error(
                    f"PhaseEncodingDirection of images is identical. IGNORING SESSION! This is very much unexpected and most likely indicates a problem in the nifti conversion or an unusual diffusion protocol. Image: {self.image.imagePath}, Image_reverse: {self.image_reverse.imagePath}")
                if self.faultyDWISessions is not None:
                    with open(self.faultyDWISessions, "a") as f:
                        f.write(str(self.inputDirectory) + ", same phase encoding of two scans" + "\n")
                self.removeData()
                return
        else :
            logger.error(
                f"Not all file lists have length 1 or 2. IGNORING SESSION! File paths: images:{images4d_filepaths}, sidecars:{sidecar_filepaths}, bvals:{bval_filepaths}, bvecs:{bvec_filepaths}. \n Input Path: {inputDirectory}")
            if self.faultyDWISessions is not None:
                with open(self.faultyDWISessions, "a") as f:
                    f.write(str(self.inputDirectory) + ", incomplete scan data" + "\n")
            self.removeData()
            return
            #raise ValueError("Invalid number of input files")
        self.read_dwi_params()
        if self.onlyMultiShell:
            if not self.is_multishell:
                logger.warning(f"OnlyMultiShell is True, but this session does not contain multiple shells. IGNORING SESSION! \n Input Path: {inputDirectory}")
                if self.faultyDWISessions is not None:
                    with open(self.faultyDWISessions, "a") as f:
                        f.write(str(self.inputDirectory) + ", no multishell protocol, but onlyMultiShell was set to true" + "\n")
                self.removeData()



    def removeData(self):
        self.image = None
        self.bval = None
        self.bvec = None
        self.image_reverse = None
        self.bval_reverse = None
        self.bvec_reverse = None

    def getImagepath(self):
        return self.image.imagePath

    def get_image_sidecar(self):
        return self.image.jsonPath

    def get_bval_path(self):
        return self.bval

    def get_bvec_path(self):
        return self.bvec

    def trackingSuitable(self):
        if self.is_non_gaussian and self.is_multishell:
            return True
        else:
            return False

    def hasSlicetiming(self):
        if self.image.getAttribute("SliceTiming") is not None:
            return True
        else:
            return False

    @staticmethod
    def bvalFileHasb1000(bval_path):
        _, bvals_rounded = DWI.read_bvals(bval_path)
        return 1000 in bvals_rounded

    @staticmethod
    def getNb1000(bval_path):
        _, bvals_rounded = DWI.read_bvals(bval_path)
        return sum([x == 1000 for x in bvals_rounded])

    # # Oudated method, new one is entierly within python.
    # @staticmethod
    # def getNb1000_mif(mif_path):
    #     tmp_path = tempfile.mktemp(suffix=".json")
    #
    #     try:
    #         # mrinfo writes JSON directly into tmp_path
    #         subprocess.run(
    #             ["mrinfo", mif_path, "-json_all", tmp_path],
    #             check=True
    #         )
    #
    #         with open(tmp_path, "r") as f:
    #             meta = json.load(f)
    #
    #         # --- 1) Preferred MRtrix location: meta["dwi"] ---
    #         if "dw_scheme" in meta['keyval']:
    #             bvals = [v[3] for v in meta["keyval"]["dw_scheme"]]
    #             bvalsRounded = list([np.round(y / DWI.bval_tol) * DWI.bval_tol for y in bvals])
    #             return sum([x == 1000 for x in bvalsRounded])
    #
    #         # --- 3) No diffusion info at all ---
    #         return None
    #
    #     finally:
    #         if os.path.exists(tmp_path):
    #             os.remove(tmp_path)

    @staticmethod
    def getNb1000_mif(mif_path):
        from mrtrix3.io import load_mrtrix
        if mif_path.exists():
            try:
                f = load_mrtrix(str(mif_path), header_only=True)
                bvals = [v[3] for v in f.grad]
                bvalsRounded = list([np.round(y / DWI.bval_tol) * DWI.bval_tol for y in bvals])
                return sum([x == 1000 for x in bvalsRounded])
            except Exception as e:
                logger.error(f"Could not read mif file {mif_path} for b1000 count, returning None. Error: {e}")
        else:
            logger.warning(f"MIF file {mif_path} does not exist for reading b1000 count, returning None.")
        return None


    @staticmethod
    def getShellDescription(bval_path):
        _, bvals_rounded = DWI.read_bvals(bval_path)
        return "/".join([str(int(x)) for x in sorted(set(bvals_rounded))])

    @staticmethod
    def getShellDescriptionExtensive(bval_path):
        from collections import Counter
        _, bvals_rounded = DWI.read_bvals(bval_path)
        counts = Counter(bvals_rounded)
        return "/".join(f"{n}x{int(v)}" for v, n in sorted(counts.items()))

    @staticmethod
    def read_bvals(bval_path):
        if os.path.exists(bval_path):
            diffShemeExact = pd.read_csv(bval_path, header=None, sep=r'\s+', nrows=1, dtype=float).values.flatten().tolist()
            diffShemeRounded = list([np.round(y / DWI.bval_tol) * DWI.bval_tol for y in diffShemeExact])
            return diffShemeExact, diffShemeRounded
        else:
            return None

    @staticmethod
    def setBvalTol(bval_tol: int):
        logger.process(f"Setting bval tolerance for shelled dat and b0 variations to: {bval_tol}")
        DWI.bval_tol = bval_tol

    @staticmethod
    def phaseEncodingDirectionWithNameRecovery(image: ImageWithSideCar):
        if not image.getAttribute('SeriesDescription'):
            return image.getAttribute("PhaseEncodingAxis")
        logger.info(
            f"Image phase encoding direction attribute not available from json sidecar. Matching based on name: {image.getAttribute('SeriesDescription')}")
        if "ap" in image.getAttribute("SeriesDescription").lower() and "pa" not in image.getAttribute("SeriesDescription").lower():
            logger.warning(
                f"Image phase encoding direction attribute not available from json sidecar. Matching based on name: -j /// {image.getAttribute("SeriesDescription")}")
            return "j-"

        elif "pa" in image.getAttribute("SeriesDescription").lower() and "ap" not in image.getAttribute("SeriesDescription").lower():
            logger.warning(
                f"Image phase encoding direction attribute not available from json sidecar. Matching based on name: j /// {image.getAttribute("SeriesDescription")}")
            return "j"

        else:
            return image.getAttribute("PhaseEncodingAxis")

    def read_dwi_params(self):
        if self.image and self.image.imagePath.exists():
            if self.bval.exists():
                # self.bval_vec = np.genfromtxt(self.bval, dtype=int, delimiter=' ', names=None) # some files have multiple spaces as seperator, the this does not work
                # self.diffShemeExact = pd.read_csv(self.bval, header=None, sep=r'\s+', nrows=1, dtype=float).values.flatten().tolist()
                # self.diffShemeRounded = list([np.round(y / 10) * 10 for y in self.diffShemeExact])
                self.diffShemeExact, self.diffShemeRounded = DWI.read_bvals(self.bval)
                if not DWI.bavl_rounding_warning_thrown and len(self.diffShemeRounded) != len(self.diffShemeExact):
                    logger.error(f"DWI bval file contains minor variations in diffusion strength, shells will be rounded to determine protocol structure. Original: {self.diffShemeExact}, rounded: {self.diffShemeRounded}")
                self.nb0s = sum([x <= DWI.bval_tol for x in self.diffShemeExact])
                if self.nb0s > 0:
                    self.contains_b0 = True
                    numerator = 1
                else:
                    self.contains_b0 = False
                    numerator = 0
                if any([x > self.non_gaussian_cutoff for x in self.diffShemeRounded]):
                    self.is_non_gaussian = True
                else:
                    self.is_non_gaussian = False

                if len(set(self.diffShemeRounded)) > (1 + numerator):
                    self.is_multishell = True
                else:
                    self.is_multishell = False

                if len(set(self.diffShemeRounded)) > (len(self.diffShemeRounded) / 3):
                    self.is_shelled = False
                else:
                    self.is_shelled = True
                self.image_encoding_direction = self.image.getAttribute("PhaseEncodingDirection")
                if not self.image_encoding_direction:
                    self.image_encoding_direction = DWI.phaseEncodingDirectionWithNameRecovery(self.image)


            else:
                return False
            if self.bvec.exists():
                # self.bvec_mat = np.genfromtxt(self.bvec, dtype=int, delimiter=' ', names=None)
                self.bvec_mat = pd.read_csv(self.bvec, header=None, sep=r'\s+', nrows=3, dtype=float).to_numpy()
                self.report = DWI.analyze_protocol(bvals=self.diffShemeExact,
                                                   bvecs=self.bvec_mat,
                                                   b_tol=DWI.bval_tol,
                                                   b0_max=DWI.bval_tol)
                self.is_fullshell = all([r["is_full_shell"] for r in self.report])
            else:
                return False
        self.TotalReadoutTime = self.image.getAttribute("TotalReadoutTime")
        if not self.TotalReadoutTime:
            self.TotalReadoutTime = self.image.getAttribute("EstimatedTotalReadoutTime")

        if self.image_reverse and self.image_reverse.imagePath.exists(acceptCache = True):
            if self.bval_reverse.exists(acceptCache = True):
                # self.bval_vec = np.genfromtxt(self.bval, dtype=int, delimiter=' ', names=None) # some files have multiple spaces as seperator, the this does not work
                self.diffShemeExact_reverse = pd.read_csv(self.bval_reverse, header=None, sep=r'\s+', nrows=1, dtype=float).values.flatten().tolist()
                self.diffShemeRounded_reverse = list([np.round(y / 10) * 10 for y in self.diffShemeExact_reverse])
                if not DWI.bavl_rounding_warning_thrown and len(self.diffShemeRounded_reverse) != len(self.diffShemeExact_reverse):
                    logger.error(f"DWI bval file contains minor variations in diffusion strength, shells will be rounded to determine protocol structure. Original: {self.diffShemeExact}, rounded: {self.diffShemeRounded}")
                self.nb0s_reverse = sum([x <= DWI.bval_tol for x in self.diffShemeExact_reverse])
                if self.nb0s_reverse > 0:
                    self.contains_b0_reverse = True
                    numerator_reverse = 1
                else:
                    self.contains_b0_reverse = False
                    numerator_reverse = 0
                if any([x > self.non_gaussian_cutoff for x in self.diffShemeRounded_reverse]):
                    self.is_non_gaussian_reverse = True
                else:
                    self.is_non_gaussian_reverse = False

                if len(set(self.diffShemeRounded_reverse)) == (1 + numerator_reverse):
                    self.is_multishell_reverse = True
                else:
                    self.is_multishell_reverse = False
                self.image_encoding_direction_reverse = self.image_reverse.getAttribute("PhaseEncodingDirection")
                if not self.image_encoding_direction_reverse:
                    self.image_encoding_direction_reverse = DWI.phaseEncodingDirectionWithNameRecovery(self.image_reverse)
            else:
                return False
            if self.bvec.exists(acceptCache = True):
                # self.bvec_mat = np.genfromtxt(self.bvec, dtype=int, delimiter=' ', names=None)
                self.bvec_mat_reverse = pd.read_csv(self.bvec_reverse, header=None, sep=r'\s+', nrows=3, dtype=float).to_numpy()
                self.report_reverse = DWI.analyze_protocol(bvals=self.diffShemeExact_reverse,
                                                           bvecs=self.bvec_mat_reverse,
                                                           b_tol=DWI.bval_tol,
                                                           b0_max=DWI.bval_tol)
                self.is_fullshell_reverse  = all([r["is_full_shell"] for r in self.report_reverse])
            else:
                return False
            self.TotalReadoutTime_reverse = self.image_reverse.getAttribute("TotalReadoutTime")
            if not self.TotalReadoutTime_reverse:
                self.TotalReadoutTime_reverse = self.image_reverse.getAttribute("EstimatedTotalReadoutTime")
        return True

    def createAcqpramAndIndex(self, acqparamFile_topup: Path, acqaramFile_eddy: Path, indexFile: Path):
        l1pdir = DWI.phaseEncodingTransformToTable(self.image_encoding_direction)
        if self.image_reverse:
            l2pdir = DWI.phaseEncodingTransformToTable(self.image_encoding_direction_reverse)
        else:
            l2pdir = DWI.phaseEncodingTransformToTable(self.image_encoding_direction)
        if l1pdir is None or l2pdir is None:
            logger.error("Could not create Acqpram for image file, missing phase encoding direction.")
        l1trt = str(self.TotalReadoutTime)
        if self.image_reverse:
            l2trt = str(self.TotalReadoutTime_reverse)
        else :
            l2trt = "0"
        with open(acqparamFile_topup, "w") as f:
            f.writelines([l1pdir + " " + l1trt + "\n", l2pdir + " " + l2trt + "\n"])
        with open(acqaramFile_eddy, "w") as f:
            f.writelines([l1pdir + " " + l1trt + "\n"])
        with open(indexFile, "w") as f:
            f.write(" ".join(itertools.repeat("1", len(self.diffShemeExact))))
        return True




    @staticmethod
    def phaseEncodingTransformToTable(phaseEncodingDirection: str):
        # “i”, “i-”, “j”, “j-”, “k”, “k-”
        match phaseEncodingDirection:
            case "i":
                return "1 0 0"
            case "i-":
                return "-1 0 0"
            case "j":
                return "0 1 0"
            case "j-":
                return "0 -1 0"
            case "k":
                return "0 0 1"
            case "k-":
                return "0 0 -1"
            case _:
                return None


    def validate(self) -> bool:
        if self.image is None or self.bval is None or self.bvec is None:
            return False
        if len(self.diffShemeExact) < self.minDirections:
            logger.error(f"Not enough directions in bval file ({len(self.diffShemeExact)} < {self.minDirections}): {self.image.imagePath}. IGNORING SESSION!")
            if self.faultyDWISessions is not None:
                with open(self.faultyDWISessions, "a") as f:
                    f.write(str(self.inputDirectory) + f", Not enough b-values, < {self.minDirections}" + "\n")
            return False
        return True

    def render_rotation_self(self, filename: Path):
        if not filename.exists() and not filename.clobber:
            DWI.render_rotation(bvals=self.diffShemeRounded,
                                bvecs=self.bvec_mat,
                                report = self.report,
                                filename=str(filename),
                                figsize=(4, 4), dpi=104, elev=20, frames=20, fps=6, scale_mode="relative")


    @staticmethod
    def has_antipodes(vectors, ang_tol_deg=1.0):
        """
        Determine if for each unique direction, its antipode is present
        within angular tolerance. Returns True if full-shell (antipodal
        coverage), False if half-shell.
        """

        from collections import defaultdict
        v = DWI.normalize_vectors(vectors)
        n = len(v)
        if n == 0:
            return False
        cos_tol = np.cos(np.deg2rad(ang_tol_deg))

        # Build a quick search structure by hashing rounded coords
        def key(vec, k=3):
            return tuple(np.round(vec, k))

        buckets = defaultdict(list)
        for i, vec in enumerate(v):
            buckets[key(vec)].append(i)
        # For each direction, check existence of antipode within tolerance
        for i in range(n):
            antipode = -v[i]
            # candidates: check near rounded key and neighboring roundings
            found = False
            # Try multiple rounding granularities for robustness
            for k in (3, 2, 4):
                cand = buckets.get(tuple(np.round(antipode, k)), [])
                if cand:
                    # verify angular match
                    if np.max(v[cand] @ antipode) >= cos_tol:
                        found = True
                        break
            if not found:
                # also do a brute-force fallback if hashing misses
                dots = v @ antipode
                if np.max(dots) >= cos_tol:
                    found = True
            if not found:
                return False
        return True

    @staticmethod
    def normalize_vectors(bvecs, eps=1e-12):
        bvecs = np.asarray(bvecs, dtype=float)
        norms = np.linalg.norm(bvecs, axis=1, keepdims=True)
        norms = np.where(norms < eps, 1.0, norms)
        return bvecs / norms

    @staticmethod
    def group_shells(bvals, tol=50):
        bvals = np.asarray(bvals).astype(float)
        sorted_idx = np.argsort(bvals)
        shells = []
        for idx in sorted_idx:
            b = bvals[idx]
            placed = False
            for sb, members in shells:
                if abs(b - sb) <= tol:
                    members.append(idx)
                    placed = True
                    break
            if not placed:
                shells.append([b, [idx]])
        shell_map = {}
        for _, members in shells:
            b_mean = float(np.mean(bvals[members]))
            shell_map[b_mean] = members
        return shell_map

    @staticmethod
    def normalize_vectors(bvecs, eps=1e-12):
        bvecs = np.asarray(bvecs, dtype=float)
        norms = np.linalg.norm(bvecs, axis=1, keepdims=True)
        norms = np.where(norms < eps, 1.0, norms)
        return bvecs / norms

    @staticmethod
    def unique_directions(vectors, ang_tol_deg=1.0):
        v = DWI.normalize_vectors(vectors)
        used = np.zeros(len(v), dtype=bool)
        reps = []
        groups = []
        cos_tol = np.cos(np.deg2rad(ang_tol_deg))
        for i in range(len(v)):
            if used[i]:
                continue
            rep = v[i]
            same = []
            for j in range(i, len(v)):
                if used[j]:
                    continue
                c = np.dot(rep, v[j])
                if c >= cos_tol:
                    same.append(j)
                    used[j] = True
            reps.append(i)
            groups.append(same)
        return reps, groups

    @staticmethod
    def is_fullshell(vectors):
        if not any(vectors[:, 0] < 0):
            return False
        if not any(vectors[:, 1] < 0):
            return False
        if not any(vectors[:, 2] < 0):
            return False
        return True

    @staticmethod
    def analyze_protocol(bvals, bvecs, b_tol=10, ang_tol_deg=1.0, exclude_b0=True, b0_max=20):
        bvals = np.asarray(bvals).astype(float)
        bvecs = np.asarray(bvecs).astype(float)
        if bvecs.shape[1] != 3:
            bvecs = np.transpose(bvecs)
        assert bvecs.shape[1] == 3 and bvecs.shape[0] == bvals.shape[0], "Mismatched bvals/bvecs shape:\n bvals: {}\n bvecs: {}".format(bvals.shape, bvecs.shape)
        shells = DWI.group_shells(bvals, tol=b_tol)
        report = []
        for shell_b, idxs in sorted(shells.items(), key=lambda kv: kv[0]):
            if exclude_b0 and shell_b <= b0_max:
                continue
            vecs = bvecs[idxs]
            reps, _ = DWI.unique_directions(vecs, ang_tol_deg=ang_tol_deg)
            n_dirs = len(reps)
            full = DWI.is_fullshell(vecs)
            report.append({
                "shell_b": shell_b,
                "indices": idxs,
                "n_dirs": n_dirs,
                "is_full_shell": full
            })
        return report

    @staticmethod
    def plot_shells_as_arrows(ax, bvals, bvecs, report, elev=20, azim=30, scale_mode="relative"):
        """
        Plot arrows (quivers) from origin in direction of b-vectors.
        Arrow length is scaled by corresponding b-value.
        """

        bvals = np.asarray(bvals).astype(float)
        bvecs = DWI.normalize_vectors(np.asarray(bvecs).astype(float))

        # Scaling
        all_idxs = np.concatenate([np.asarray(s["indices"], dtype=int) for s in report]) if report else np.array([], dtype=int)
        b_for_scale = bvals[all_idxs] if len(all_idxs) else np.array([1.0])
        b_max = float(np.max(b_for_scale)) if np.any(b_for_scale > 0) else 1.0

        def length_from_b(b):
            if scale_mode == "absolute":
                return b
            return 0.2 + 0.8 * (b / b_max if b_max > 0 else 0.0)

        color_map1 = ["#E41A1C", "#4DAF4A", "#984EA3", "#F781BF", "#FF7F00", "#A65628", "#377EB8"]
        color_map = colors.ListedColormap(color_map1)
        # colors = plt.get_cmap('tab10', max(1, len(report)))

        legend_handles = []
        for i, shell in enumerate(report):
            idxs = np.asarray(shell["indices"], dtype=int)
            vecs = bvecs[idxs]
            bs = bvals[idxs]
            lengths = np.vectorize(length_from_b)(bs)
            U = vecs[:, 0] * lengths
            V = vecs[:, 1] * lengths
            W = vecs[:, 2] * lengths

            ax.quiver(
                np.zeros_like(U), np.zeros_like(V), np.zeros_like(W),
                U, V, W,
                length=1.0, normalize=False, color=color_map(i), linewidth=0.8, arrow_length_ratio=0.12, alpha=0.4,
            )

            # Build legend entry per shell (color only)
            label = f"b≈{int(round(shell['shell_b']))} | {shell['n_dirs']} dirs | {'full' if shell['is_full_shell'] else 'half'}"
            legend_handles.append(Line2D([0], [0], color=color_map(i), lw=3, label=label))

        # # Context sphere
        # u = np.linspace(0, 2*np.pi, 60)
        # v = np.linspace(0, np.pi, 30)
        # xs = np.outer(np.cos(u), np.sin(v))
        # ys = np.outer(np.sin(u), np.sin(v))
        # zs = np.outer(np.ones_like(u), np.cos(v))
        # ax.plot_wireframe(xs, ys, zs, rstride=6, cstride=6, color='gray', alpha=0.3, linewidth=1)

        ax.set_box_aspect([1, 1, 1])
        ax.set_xlim([-1, 1])
        ax.set_ylim([-1, 1])
        ax.set_zlim([-1, 1])
        ax.view_init(elev=elev, azim=azim)
        ax.set_xlabel('X')
        ax.set_ylabel('Y')
        ax.set_zlabel('Z')

        # # Color legend for shells
        # ax.legend(handles=legend_handles, title="b-shells", loc='lower center', bbox_to_anchor=(0.5, 0.0), borderaxespad=0.05)

        plt.tight_layout()
        ax.grid(False)
        ax.set_xticks([])
        ax.set_yticks([])
        ax.set_zticks([])
        return ax, legend_handles

    @staticmethod
    def render_rotation(bvals, bvecs, report, filename, figsize=(4, 4), dpi=72, elev=20, frames=45, fps=8, scale_mode="relative"):
        """
        Create a 360° rotation animation around the vertical axis (azimuth).
        filename: ends with .mp4 (preferred) or .gif (needs ImageMagick or Pillow writer).
        """
        fig = plt.figure(figsize=figsize)
        ax = fig.add_subplot(111, projection='3d')
        if bvecs.shape[1] != 3:
            bvecs = np.transpose(bvecs)
        _, legend_handles = DWI.plot_shells_as_arrows(ax, bvals, bvecs, report, scale_mode=scale_mode)

        # Color legend for shells
        # ax.legend(handles=legend_handles, title="b-shells", loc='lower center', bbox_to_anchor=(0.5, 0.0), borderaxespad=0.05)
        fig.legend(
            handles=legend_handles,
            title="b-shells",
            loc='lower center',
            # bbox_to_anchor=(0.5, -0.2),
            ncol = 1
        )

        def init():
            ax.view_init(elev=elev, azim=0)
            return (fig,)

        def animate(f):
            az = 360.0 * (f / frames)
            ax.view_init(elev=elev, azim=az)
            return (fig,)

        anim = animation.FuncAnimation(fig, animate, init_func=init, frames=frames, interval=1000 / fps, blit=False)

        if filename.lower().endswith(".mp4"):
            try:
                writer = animation.FFMpegWriter(fps=fps, bitrate=3000)
                anim.save(filename, writer=writer, dpi=dpi)
            except Exception as e:
                print("FFmpeg writer not available or failed:", e)
                print("Try installing FFmpeg, or save as GIF instead.")
        elif filename.lower().endswith(".gif"):
            try:
                anim.save(filename, writer='pillow', fps=fps)
            except Exception as e:
                print("Pillow writer not available or failed:", e)
                print("Ensure Pillow is installed and try again.")
        else:
            print("Unsupported extension. Use .mp4 or .gif.")

        plt.close(fig)