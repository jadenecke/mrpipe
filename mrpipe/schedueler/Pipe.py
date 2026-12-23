import asyncio
import contextlib
import glob
import io
import os
import re
import shutil
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import threading
from enum import Enum
from itertools import combinations
from typing import Dict
from typing import List

import dagviz
import matplotlib.patches as mpatches
import matplotlib.pyplot as plt
import networkx as nx
import numpy as np
import pandas as pd
import yaml
from dagviz.render import render
from dagviz.style.metro import svg_renderer
from matplotlib.colors import ListedColormap
from networkx.drawing.nx_agraph import write_dot
from tabulate import tabulate
from tqdm import tqdm

from mrpipe.Helper import Helper
from mrpipe.meta import LoggerModule, InputParser
from mrpipe.meta.ImageSeries import DWI as DWISeries
from mrpipe.meta.ImageSeries import MEGRE as MEGRESeries
from mrpipe.meta.ImageWithSideCar import ImageWithSideCar
from mrpipe.meta.LogToDB import LogToDB
from mrpipe.meta.PathClass import Path
from mrpipe.meta.Session import Session
from mrpipe.meta.Subject import Subject
from mrpipe.modalityModules.Modalities import Modalities
from mrpipe.modalityModules.ModuleList import ProcessingModuleConfig
from mrpipe.modalityModules.PathDicts.BasePaths import PathBase
from mrpipe.modalityModules.PathDicts.LibPaths import LibPaths
from mrpipe.modalityModules.PathDicts.Templates import Templates
from mrpipe.modalityModules.ProcessingModule import ProcessingModule
from mrpipe.schedueler import PipeJob
from mrpipe.schedueler.Scheduler import ProcessStatus, Scheduler



logger = LoggerModule.Logger()

def thread_excepthook(args):
    global_excepthook(args.exc_type, args.exc_value, args.exc_traceback)

threading.excepthook = thread_excepthook


class PipeStatus(Enum):
    UNCONFIGURED = "unconfigured"
    CONFIGURED = "configured"
    RUNNING = "running"
    FINISHED = "finished"
    ERROR = "error"


class Pipe:
    modalityNamesFile = "ModalityNames.yml"
    def __init__(self,  args, maxcpus: int = 1, maxMemory: int = 2):
        self.maxcpus = maxcpus
        self.maxMemory = maxMemory
        self.args = args

        # unsettable
        Scheduler.setGlobalSchedulerType(self.args.schedulerType)
        # set global args to classes
        Scheduler.setSLURMExcludeNodes(self.args.excludeNodes)
        DWISeries.setBvalTol(self.args.bval_tol)


        self.pathModalities = None
        self.pathT1 = None
        self.status = PipeStatus.UNCONFIGURED
        self.subjects: List[Subject] = []
        self.pathBase: PathBase = None
        self.modalitySet = {}
        self.jobList: List[PipeJob.PipeJob] = []
        self.processingModules: List[ProcessingModule] = []
        self.libPaths: LibPaths = None
        self.templates: Templates = Templates()
        self.logDB: LogToDB = None

    def createPipeJob(self):
        pass

    def appendJob(self, job):
        job = Helper.ensure_list(job)
        for el in job:
            if isinstance(el, PipeJob.PipeJob):
                for instance in self.jobList:
                    if el.name == instance.name:
                        logger.critical(
                            f"Can not append PipeJob: A job with that name already exists in the pipeline: {el.name}")
                        sys.exit(1)
                logger.info(f"Appending Job to Pipe: {el.name}")
                logger.debug(f"{el}")
                self.jobList.append(el)
                asyncio.run(el.pickleCallback())
            else:
                logger.error(f"Can only add PipeJobs or [PipeJobs] to a Pipe. You provided {type(job)}")

    def configure(self, reconfigure=True, filterJobs=True, drySetup=False):
        # setup pipe directory
        # set scratch dir if it was not set:

        if self.args.scratch is None:
            self.args.scratch = str(Path(os.path.abspath(os.path.join(self.args.input, os.pardir))).join("scratch"))

        self.pathBase = PathBase(self.args.input, self.args.scratch)
        if not drySetup:
            self.pathBase.pipePath.create()
        # set pipeName
        if self.args.name is None:
            self.args.name = os.path.basename(self.pathBase.basePath)
        logger.info("Pipe Name: " + self.args.name)

        if not drySetup:
            logger.info(f"Setting up sqlite database logging to {self.pathBase.logDBPath}")
            self.logDB = LogToDB(self.pathBase.logDBPath)

        # remove old files
        if not drySetup:
            self.cleanup()

        if reconfigure and not self.pathBase.libPathFile.exists():
            logger.critical("It seems like you never run mrpipe config yet. Please run mrpipe config first before you run process.")

        #write/read LibPaths:
        if self.pathBase.libPathFile.exists():
            self.libPaths = LibPaths.from_yaml(self.pathBase.libPathFile)
            if not drySetup:
                self.libPaths.to_yaml(self.pathBase.libPathFile) #write again in case of any LibPath changes which were added, so that they are added to the file.
        else:
            self.libPaths = LibPaths()
            if not drySetup:
                self.libPaths.to_yaml(self.pathBase.libPathFile)
        logger.process("Library Paths:", headline=True)
        logger.process(str(self.libPaths))

        self.identifySubjects()
        self.identifySessions()
        if reconfigure:
            self.identifyModalities()
            if not drySetup:
                self.writeModalitySetToFile()
        else:
            self.readModalitySetFromFile()
            if not drySetup:
                self.writeModalitySetToFile()

        logger.process("Configuring subject Paths:", headline=True)
        # for subject in tqdm(self.subjects):
        #     subject.configurePaths(basePaths=self.pathBase)
        with ThreadPoolExecutor(max_workers=16) as pool:
            list(tqdm(pool.map(self._configure, self.subjects), total=len(self.subjects)))
        self.cleanModalitiesAfterPathConfiguration()
        logger.process("Setting up processing modules:", headline=True)
        self.loadProcessingModules()
        self.appendProcessingModules()
        self.setupProcessingModules()

        if not drySetup:
            self.summarizeSubjects()
            if self.args.writeSubjectPaths:
                self.writeSubjectPaths()
            self.determineDependencies()  #must be before filtering to determine dependency reruns
            self.topological_sort()  # also this
            if filterJobs:
                self.filterPrecomputedJobs()

            self.visualize_dag2()
            #self.visualize_dag3()

            # Export per-modality scan inventory CSVs before running the pipe
            if not getattr(self.args, 'noScanInventory', False):
                self.export_scan_inventory()
                # try:
                #     self.export_scan_inventory()
                # except Exception as e:
                #     logger.error(f"Failed to export scan inventory: {e}")
            else:
                logger.process("Skipping scan inventory export (disabled by --noScanInventory)")

    def run(self):
        #TODO Somehow logs dir is required before made
        if self.args.scratch is None:
            self.args.scratch = str(Path(os.path.abspath(os.path.join(self.args.input, os.pardir))).join("scratch"))
        self.pathBase = PathBase(self.args.input, self.args.scratch)
        self.cleanup(deep=True)
        self.pathBase.createDirs()
        self.configure(reconfigure=False)
        self.removePrecomputedPipejobs()
        self.runPipe()

    def _configure(self, subject: Subject):
        subject.configurePaths(basePaths=self.pathBase)
        return subject

    def analyseDataStructure(self):
        # TODO infer data structure from the subject and session Descriptor within the given directory
        pass

    def runPipe(self):
        logger.process(f"Starting Pipe, looking for first job.", headline=True)
        for pipejob in self.jobList:
            if pipejob.getJobStatus() == ProcessStatus.notStarted:
                logger.process(f"Found job to start with: {pipejob.name}")
                pipejob.runJob(self.args.ignoreJobStatus)
                return
        logger.process(f"No jobs found to compute, all jobs are already done. Exiting.")

    # def determineDependencies(self):
    #     logger.process("Automatically determining dependencies...")
    #     for job in tqdm(self.jobList):
    #         for otherJob in self.jobList:
    #             if job is not otherJob:
    #                 if not otherJob.isDependency(job): #check if job is already set as dependency
    #                     for inpath in job.getTaskInFiles():
    #                         if inpath in otherJob.getTaskOutFiles():
    #                             job.setDependencies(otherJob)
    #                             break

    def filterPrecomputedJobs(self):
        logger.process("Searching for precomputed jobs.")
        for job in tqdm(self.jobList):
            job.filterPrecomputedTasks()
        # return None
        if not self.args.skipDerivativeRegeneration:
            logger.process("Looking for dependencies to be recomputed.")
            for job in tqdm(self.jobList): #needs to first check which tasks are precomputed and only after that can determine which jobs to rerun.
                job.setRecomputeDependencies()

    def determineDependencies(self):
        logger.process("Automatically determining dependencies between processing steps.", headline=True)
        output_to_job = {outpath: job for job in self.jobList for outpath in job.getTaskOutFiles()}
        # pathsAlreadyDone = []
        #TODO Fix that it grows with the number of subjects.
        for job in tqdm(self.jobList):
            # for inpath in job.getTaskInFiles():
            #     # pathName = inpath.get_varname()
            #     # if pathName in pathsAlreadyDone:
            #     #     continue
            #     if inpath in output_to_job.keys() and job is not output_to_job[inpath]:
            #         job.setDependencies(output_to_job[inpath])
            #         # pathsAlreadyDone.append(pathName)
            #TODO: Comes with the condition that the dependencies must be the same for every pipejob, as only the first job is take to determine dependencies, which might cause errors if there is different processing paths for different subjects (not for now i think)
            for inpath in job.getFirstTaskInFiles():
                if inpath in output_to_job.keys() and job is not output_to_job[inpath]:
                    job.setDependencies(output_to_job[inpath])


    def cleanup(self, deep=False):
        jobScripts = glob.glob("**/*.sh", recursive=True, root_dir=self.pathBase.pipeJobPath)
        for jobScript in jobScripts:
            os.remove(os.path.join(self.pathBase.pipeJobPath, jobScript))
        if deep:
            shutil.rmtree(str(self.pathBase.logPath))

    def removePrecomputedPipejobs(self):
        logger.process("Removing empty pipe jobs...", headline=True)
        lastValidJob = None
        countRemoved = 0
        firstValidJob = None
        for i in range(len(self.jobList)):
            # if i == 0:
            #     continue
            curJob = self.jobList[i]
            if curJob.allTasksPrecomputed():
                logger.info(f"Found and removing empty pipe job: {curJob.name}")
                if lastValidJob is None or firstValidJob is None:
                    countRemoved += 1
                    continue
                else:
                    nextJob = curJob.getNextJob()
                    if nextJob is not None:
                        logger.debug(f"Setting next job after removal of previous job for {self.jobList[lastValidJob].name} to {nextJob.name}")
                        self.jobList[lastValidJob].setNextJob(nextJob, overwrite=True)
                        countRemoved += 1
                    else:
                        self.jobList[lastValidJob].removeNextJob()
                        countRemoved += 1
            else:
                lastValidJob = i
                if firstValidJob is None:
                    firstValidJob = i


        logger.process(f"Removed {countRemoved} jobs from pipeline, {len(self.jobList) - countRemoved} jobs remaining.")

    def identifySubjects(self):
        logger.process("Identifying Subjects.", headline=True)
        potential = os.listdir(self.pathBase.bidsPath)
        subjectIncludeList = InputParser.parseSubjectInput(self.args.select_subjects)
        for path in potential:
            if re.match(self.args.subjectDescriptor, path):
                subject = str(os.path.basename(path))
                if subjectIncludeList is None or subject in subjectIncludeList:
                    self.subjects.append(Subject(subject,
                                                 Path(os.path.join(self.pathBase.bidsPath, path), isDirectory=True),
                                                 inputArgs=self.args))
                    logger.info(f'Subject found: {path}')
                else:
                    logger.debug(f'Subject found: {path}, but ignoring since it does not match the `select_subjects` regex')
        logger.process(f'Found {len(self.subjects)} subjects')

    def identifySessions(self):
        logger.process("Identifying Sessions.", headline=True)
        if self.args.modalityBeforeSession:
            logger.critical("Session matching not implemented yet, exiting.")
            sys.exit(1)
        for subject in self.subjects:
            potential = os.listdir(subject.path)
            for path in potential:
                logger.debug(path)
                if re.match(self.args.sessionDescriptor, path):
                    subject.addSession(Session(name=os.path.basename(path),
                                               path=subject.path.join(path, isDirectory=True),
                                               subjectName=subject.id))
                    logger.info(f'Session found: {path} for subject {subject}')

    def identifyModalities(self):
        #TODO DONT USE category does not work and produces an error
        logger.process(f"Identifying Modalities, looking for {self.pathBase.pipePath.join(Pipe.modalityNamesFile)}")
        if self.pathBase.pipePath.join(Pipe.modalityNamesFile).exists():
            logger.process(f"Found Modality name file in pipe directory. Using this definitions: {self.pathBase.pipePath.join('ModalityNames.yml')}")
            self.readModalitySetFromFile()
        else:
            # dummyModality = Modalities()
            for subject in self.subjects:
                for session in subject.sessions:
                    matches = session.identifyModalities()
                    if matches:
                        for suggestedModality, name in matches.items():
                            if isinstance(name, list):
                                for n in name:
                                    if n not in self.modalitySet.keys():
                                        self.modalitySet[n] = suggestedModality
                            else:
                                if name not in self.modalitySet.keys():
                                    self.modalitySet[name] = suggestedModality
            logger.process(
                f"Found {len(self.modalitySet)} modalities. This will be written to disk and you can modify them before you run the pipeline:")
            for key, value in self.modalitySet.items():
                logger.process(f'{key}: {value}')

    def summarizeSubjects(self):
        logger.process("Summerising subject data.", headline=True)
        # Summary table for the amount of available sessions
        session_summary = Counter([len(subject.sessions) for subject in self.subjects])

        # Summary table for the amount of available modality combinations
        modality_summary = Counter()
        for subject in self.subjects:
            for session in subject.sessions:
                modalities = session.modalities.available_modalities()
                for r in range(1, len(modalities) + 1):
                    for subset in combinations(modalities, r):
                        modality_summary[subset] += 1

        modality_summary = {", ".join(k): v for k, v in modality_summary.items()}

        self.summarizeSubjectsToCsv(session_summary, modality_summary)
        self.summarizeSubjectsToAscii(session_summary, modality_summary)
        #self.summarizeSubjectsToImage() #was causing issues when there are a lot of subjects&sessions: ValueError: Image size of 640x252940 pixels is too large. It must be less than 2^16 in each direction.

    def writeSubjectPaths(self):
        logger.process("Writing subject paths dictionaries to disk.", headline=True)
        for subject in tqdm(self.subjects):
            for session in subject.sessions:
                session.subjectPaths.to_yaml(session.subjectPaths.path_yaml)

    def summarizeSubjectsToCsv(self, session_summary, modality_summary):
        # Convert the Counter objects to pandas DataFrames
        session_df = pd.DataFrame.from_dict(session_summary, orient='index', columns=['Count'])
        modality_df = pd.DataFrame.from_dict(modality_summary, orient='index', columns=['Count'])

        # Write the DataFrames to CSV files
        session_df.to_csv(self.pathBase.pipePath.join("session_summary.csv"), mode='w')
        modality_df.to_csv(self.pathBase.pipePath.join("modality_summary.csv"), mode='w')

    def summarizeSubjectsToAscii(self, session_summary, modality_summary):
        # Convert the Counter objects to lists of tuples and sort them
        session_summary = sorted(session_summary.items())
        modality_summary = sorted(modality_summary.items(), key=lambda x: (-x[1], x[0]))

        # Print the session summary as an ASCII table
        logger.process("Session Summary:")
        logger.process(tabulate(session_summary, headers=['Sessions', 'Count']))

        # Print the modality summary as an ASCII table
        logger.process("Modality overview saved to {}".format(self.pathBase.pipePath))
        logger.info("Modality Summary:")
        logger.info(tabulate(modality_summary, headers=['Modalities', 'Count']))

    def summarizeSubjectsToImage(self):
        # Assuming subjects is a list of custom class instances
        # Each subject contains sessions with available modalities
        dummyModality = Modalities()
        # Calculate image dimensions
        num_rows = sum([len(subject.sessions) for subject in self.subjects])
        num_columns = len(dummyModality.modalityNames())
        availability_matrix = np.zeros((num_rows, num_columns))

        for row, session in enumerate(Helper.flatten([subject.sessions for subject in self.subjects])):
            for col, modality in enumerate(session.modalities.modalityNames()):
                availability_matrix[row, col] = any(
                    modality == m for m in session.modalities.available_modalities())

        #remove all zero columns:
        non_zero_columns = availability_matrix.any(axis=0)
        filtered_matrix = availability_matrix[:, non_zero_columns]
        xnames = [modality_name for i, modality_name in enumerate(dummyModality.modalityNames()) if non_zero_columns[i]]

        num_rows, num_columns = filtered_matrix.shape
        colors = ['#EE6677', '#228833']
        cmap_binary = ListedColormap(colors)

        # Dynamically adjust figure size based on content
        # fig, ax = plt.subplots(figsize=(num_columns * .5, num_rows * 0.2))
        # fig, ax = plt.subplots(figsize=(None, num_rows * 0.2))
        fig, ax = plt.subplots(figsize=np.add(np.multiply(plt.rcParams["figure.figsize"], [1, 1]), [0, num_rows * 0.2]))
        # Plot the filtered matrix
        ax.matshow(filtered_matrix, cmap=cmap_binary)
        plt.xticks(range(sum(non_zero_columns)), xnames, rotation=90)
        plt.yticks(range(num_rows), [f"{subject.id} / {session.name}" for subject in self.subjects for session in subject.sessions])
        plt.xlabel("Modalities")
        plt.ylabel("Subjects")
        plt.title("Modality Availability")
        # plt.colorbar(label="Availability", ticks=[0, 1])
        patches = [mpatches.Patch(color=colors[0], label="Not Available"),
                   mpatches.Patch(color=colors[1], label="Available")]
        # put those patched as legend-handles into the legend
        plt.legend(handles=patches, bbox_to_anchor=(1.05, 1), loc=2, borderaxespad=0.)

        plt.tight_layout()

        # Save the image
        plt.savefig(str(self.pathBase.pipePath.join("modalities_image.png")))
        print("Image saved as modalities_image.png")

    def appendProcessingModule(self, module: ProcessingModule):
        self.processingModules.append(module)

    def appendProcessingModules(self):
        sessionList = [session for subject in self.subjects for session in subject.sessions]
        for modulename, Module in self.processingModuleList.items():
            all_modalities_available = Module.verifyModalities(availableModalities=[m for m in self.modalitySet.values()])
            if all_modalities_available:
                logger.process(f"Appending Processing Module: {modulename}")
                module = Module(name=modulename, sessionList=sessionList, basepaths=self.pathBase, libPaths=self.libPaths, templates=self.templates, inputArgs=self.args)
                self.appendProcessingModule(module)
            else:
                logger.warning(f"Not Appending Processing Module: {modulename}, no sessions.")

    def setupProcessingModules(self):
        logger.process("Setting up Processing Modules.")
        for module in tqdm(self.processingModules):
            isSetup = module.safeSetup(self.processingModules)
            if isSetup:
                self.appendJob(module.pipeJobs)
                # logger.info("Creating missing entries in database for unprocessed jobs.")
                # self.logDB.create_entry_unprocessed(module=module) #TODO: NOT DONE YET

    def loadProcessingModules(self):
        if self.pathBase.moduleListPath.exists():
            logger.process("Loading Processing modules from file.")
            loaded_config = ProcessingModuleConfig.from_yaml(self.pathBase.moduleListPath)
            self.processingModuleList = loaded_config.construct_modules()
            logger.process(f"Loaded Processes: {self.processingModuleList}")
            loaded_config.to_yaml(self.pathBase.moduleListPath)
        else:
            logger.process("Processing modules not found yet, creating new. Feel free to modify this file to remove processing modules which are not needed.")
            self.processingModuleList = ProcessingModuleConfig()
            self.processingModuleList.to_yaml(self.pathBase.moduleListPath)
            self.processingModuleList = self.processingModuleList.construct_modules()

    def writeModalitySetToFile(self):
        with open(self.pathBase.pipePath.join(Pipe.modalityNamesFile), 'w') as outfile:
            outfile.write(f"# please use only this modalities: {Modalities().modalityNames()}.\n" +
                          yaml.dump(self.modalitySet))

    def readModalitySetFromFile(self):
        # must not only load it from disk, but also go through all subject/sessions to verify that the modality paths are updated if there were changes.
        with open(self.pathBase.pipePath.join(Pipe.modalityNamesFile), 'r') as infile:
            self.modalitySet = yaml.safe_load(infile)
            logger.debug(f"Loaded {self.modalitySet}")
        if not self.modalitySet:
            self.modalitySet = {}
        #TODO: It seems like different modality paths which have the same modality are lost when read from file. Presumably its because of the dict key/value swapping and key conflicts. Investigate-
        for subject in self.subjects:
            for session in subject.sessions:
                if session:
                    matches = session.identifyModalities(self.modalitySet)
                    if matches:
                        for suggestedModality, name in matches.items():
                            if isinstance(name, list): #specifically only for the DontUse list.
                                for n in name:
                                    if n not in self.modalitySet.keys():
                                        logger.process(
                                            f"Appending newly defined Modality: {(name, suggestedModality)}")
                                        self.modalitySet[n] = suggestedModality
                            else:
                                if name not in self.modalitySet.keys():
                                    logger.process(f"Appending newly defined Modality: {(name, suggestedModality)}")
                                    self.modalitySet[name] = suggestedModality
                    session.modalities.adjustModalities(self.modalitySet)
                else:
                    logger.warning(f"No modalities found for subject {subject} in session {session}")
        if self.args.mode == "process":
            logger.process(f"Loaded {len(self.modalitySet)} modalities:")
        else:
            logger.process(f"Loaded {len(self.modalitySet)} modalities. You can still modify them before you run the pipeline:")
        for key, value in self.modalitySet.items():
            logger.process(f'{key}: {value}')


    def cleanModalitiesAfterPathConfiguration(self):
        logger.process("Cleaning subjects modalities for which no data or only invalid data was found.")
        for subject in self.subjects:
            for session in subject.sessions:
                if session:
                    for mod in session.modalities.available_modalities():
                        if not getattr(session.subjectPaths, mod, None):
                            session.modalities.removeModality(mod)

    def topological_sort(self):
        logger.process("Sorting jobs for processing order.")
        job_dict = {job.job.jobDir: job for job in self.jobList}
        stack = []
        for job in self.jobList:
            if not job.dag_visited:
                if not self.dfs(job, stack, job_dict):
                    logger.critical(
                        "Cyclic dependency graph: Can not solve the order in which to execute jobs, because there is a dependency circle.")
                    return
        # stack.reverse() #i dont think that is necessary, as the first job to be executed should be [0], except for if my printing is wrong
        self.jobList = stack
        logger.info("Setting nextJobs for each job after topological sort")
        for index, job in enumerate(self.jobList):
            if index < len(self.jobList) - 1:
                logger.debug(f'setting job dependency after sort: {index}')
                self.jobList[index].setNextJob(self.jobList[index + 1])
            self.jobList[index].name = str(index) + "-" + self.jobList[index].name


    def dfs(self, job, stack, job_dict):  # depth first search
        if job.dag_processing:
            return False
        job.dag_processing = True
        for dependencyPath in job.getDependencies():
            dependency = job_dict[dependencyPath]
            if not dependency.dag_visited:
                if not self.dfs(dependency, stack, job_dict):
                    return False
        job.dag_visited = True
        job.dag_processing = False
        stack.append(job)
        return True

    def visualize_dag(self):
        figure_width = 10 + 2 * len(self.jobList)
        plt.figure(figsize=(figure_width, 6))
        ax = plt.gca()
        job_dict = {job.job.jobDir: job for job in self.jobList}
        G = nx.DiGraph()
        for job in self.jobList:
            G.add_node(job.name)
            for dependency_id in job.getDependencies():
                G.add_edge(job_dict[dependency_id].name, job.name)

        # Create a new position dictionary based on execution order
        pos = {job.name: (i * 0.4, 0) for i, job in
               enumerate(self.jobList)}  # Adjust the x-coordinate increment here for 60% overlap

        # Adjust y-coordinates based on dependencies
        for job in self.jobList:
            dependencies = job.getDependencies()
            if dependencies:
                max_y = max(pos[job_dict[dep_id].name][1] for dep_id in dependencies)
                pos[job.name] = (pos[job.name][0], max_y - 0.02)  # Adjust the y-coordinate increment here

        # Draw nodes with box shape
        for node in G.nodes():
            ax.add_patch(mpatches.Rectangle(pos[node], 0.1, 0.1, facecolor="skyblue", edgecolor='black'))

        # Draw edges with half circle
        for edge in G.edges():
            start, end = pos[edge[0]], pos[edge[1]]
            patch = mpatches.FancyArrowPatch(start, end, connectionstyle="arc3,rad=.5", arrowstyle="-|>",
                                             mutation_scale=20, lw=1, color="k")
            ax.add_patch(patch)

        # Draw labels
        for node, (x, y) in pos.items():
            plt.text(x, y, node, fontsize=12, ha='center', va='center')

        plt.savefig(os.path.join(self.pathBase.pipePath, "DependencyGraph.png"), bbox_inches="tight")

    def visualize_dag2(self):
        logger.process("Creating Pipeline visualisation.")
        job_dict = {job.job.jobDir: job for job in self.jobList}
        G = nx.DiGraph()
        for job in self.jobList:
            G.add_node(job.name, community=job.moduleName)
            for dependency_id in job.getDependencies():
                G.add_edge(job_dict[dependency_id].name, job.name)

        r = dagviz.make_abstract_plot(G) #, order=[job.name for job in self.jobList] # lets see, orders in the actual processing order
        rsvg = render(r, dagviz.style.metro.svg_renderer())
        with open(self.pathBase.pipePath.join("DependencyGraph2.svg"), "wt") as fs:
            fs.write(rsvg)

    def visualize_dagPM4Py(self):
        job_dict = {job.job.jobDir: job for job in self.jobList}
        G = nx.DiGraph()
        for job in self.jobList:
            G.add_node(job.name, community=job.moduleName)
            for dependency_id in job.getDependencies():
                G.add_edge(job_dict[dependency_id].name, job.name)

        # pm4py.convert.

    def visualize_dag3(self):
        #TODO broken (requires pygraphviz)
        job_dict = {job.job.jobDir: job for job in self.jobList}
        plt.figure(figsize=(12, 12))
        #ax = plt.gca()
        G = nx.DiGraph()
        for idx, job in enumerate(self.jobList):
            G.add_node(job.name, community=job.moduleName) #, layer=idx)
            for dependency_id in job.getDependencies():
                G.add_edge(job_dict[dependency_id].name, job.name)

        # pos = nx.multipartite_layout(G, subset_key="layer")
        pos = nx.spring_layout(G)

        #for idx, p in enumerate(pos.values()):
        #    p[1] += np.linspace(1, -1, len(pos))[idx]


        communities = set(nx.get_node_attributes(G, 'community').values())
        colors = plt.cm.rainbow(np.linspace(0, 1, len(communities)))
        community_color_dict = dict(zip(communities, colors))
        node_colors = [community_color_dict[G.nodes[node]['community']] for node in G.nodes]
        nx.draw(G, pos, node_color=node_colors, with_labels=True)
        nx.write_graphml(G, os.path.join(self.pathBase.pipePath, "graph.graphml"))
        write_dot(G, os.path.join(self.pathBase.pipePath, "graph.dot"))
        plt.legend()

        #for edge in G.edges():
        #    start, end = pos[edge[0]], pos[edge[1]]
        #    patch = mpatches.FancyArrowPatch(start, end, connectionstyle="arc3,rad=.5", arrowstyle="-|>",
        #                                     mutation_scale=20, lw=1, color="k")
        #    ax.add_patch(patch)
        plt.savefig(os.path.join(self.pathBase.pipePath, "DependencyGraph3.png"), dpi=300, bbox_inches='tight')

    def create_flow_charts(self, output_path=None, mode="per_module"):
        """
        Creates flow charts for processing modules with different visualization modes.

        Args:
            output_path (str, optional): Path where the flow chart image will be saved.
                                       If None, saves to the module's job directory.
            mode (str): Visualization mode:
                       - "per_module": One flow chart per module (default)
                       - "all_modules": Single comprehensive flow chart with all modules
                       - "minimal": Single flow chart with minimal design (task names only, file nodes as dots)

        Returns:
            str or list: Path(s) to the saved flow chart image(s)
        """
        from graphviz import Digraph # noqa: F401

        moduleDict = {module.moduleName: module for module in self.processingModules}

        if mode == "per_module":
            return self._create_per_module_flow_charts(moduleDict, output_path)
        elif mode == "all_modules":
            return self._create_all_modules_flow_chart(moduleDict, output_path, minimal=False)
        elif mode == "minimal":
            return self._create_all_modules_flow_chart(moduleDict, output_path, minimal=True)
        else:
            raise ValueError(f"Unknown mode: {mode}. Supported modes: 'per_module', 'all_modules', 'minimal'")

    def _create_per_module_flow_charts(self, moduleDict, output_path):
        """Create one flow chart per module (original behavior)"""
        from graphviz import Digraph # noqa: F401
        import os
        import re

        chart_paths = []

        for module in self.processingModules:
            logger.process(f"Creating flow chart for module: {module.moduleName}")

            # Create output directory if it doesn't exist
            output_dir = os.path.join(module.basepaths.pipePath, "flow_charts")
            if not os.path.exists(output_dir):
                os.makedirs(output_dir)
            output_path = os.path.join(output_dir, f"{module.moduleName}_flow_chart")

            #Create a directed graph with left-to-right layout
            flow_chart_comment = f'Flow Chart for {module.moduleName}'
            G = Digraph(name=f'{module.moduleName}_flow_chart',
                        comment=flow_chart_comment)

            # Set graph attributes for better layout
            G.attr(rankdir='LR')  # Left to right layout
            G.attr('graph', splines='ortho')  # Orthogonal edges
            G.attr('node', shape='box', style='filled', fontname='Arial', fontsize='10')
            G.attr('edge', fontname='Arial', fontsize='8')
            G.attr('graph', nodesep='0.5', ranksep='0.5')

            # Add the Digraph comment as a header
            G.attr(label=flow_chart_comment, labelloc='t', fontsize='16', fontname='Arial Bold')

            # Create module clusters
            graph_modules = {"Raw Files": []}

            # Add module dependencies first (to position them on the sides)
            dep_modules = []
            if module.moduleDependencies:
                [dep_modules.append(m) for m in module.moduleDependencies]
                dep_modules_length = 0
                while len(dep_modules) != dep_modules_length:
                    dep_modules_length = len(dep_modules)
                    for name, mod in moduleDict.items():
                        if mod.moduleDependencies:
                            [dep_modules.append(m) for m in mod.moduleDependencies if m not in dep_modules]

                # Create a cluster for each dependency module
                for dep_module in dep_modules:
                    graph_modules[dep_module] = []

            # Add main module last (to position it in the center)
            graph_modules[module.moduleName] = []  # Main module

            # Track all files to create unique file nodes
            file_nodes = {}  # Maps file path to node ID
            external_files = {}  # Files that come from other modules, mapped to their module

            # Pattern to extract abstract file path (remove subject and session IDs)
            # This pattern matches sub-XXXX_ses-XXXX in file paths
            pattern = r'sub-[^_]+_ses-[^_]+'

            logger.process(f"Looking through Pipejobs to determine structure for: {module.moduleName}")
            # First pass: identify all files and their sources/destinations
            for jobExternal in module.pipeJobs:
                job_name = jobExternal.name
                # Only add job to its own module's cluster
                #graph_modules[module.moduleName].append(job_name)

                # Process tasks in the job
                task = jobExternal.job.taskList[0]
                task_name = f"{job_name}/{task.name}"
                # Only add task to its own module's cluster
                graph_modules[module.moduleName].append(task_name)
                logger.info(f"Adding task to Module: {task_name}")

                # Check if input files come from this module or external
                for in_file in task.inFiles:
                    file_path = str(in_file)
                    # Create abstract file path by replacing subject and session IDs
                    abstract_path = re.sub(pattern, "subject_session", file_path)
                    file_name = os.path.basename(abstract_path)

                    # Check if this file is produced by any task in this module
                    is_external = True
                    source_module = None
                    for other_job in module.pipeJobs:
                        other_task = other_job.job.taskList[0]
                        if any(re.sub(pattern, "subject_session", str(out_file)) == abstract_path for out_file in other_task.outFiles):
                            is_external = False
                            #source_task = f"{other_job.name}/{other_task.name}"
                            break
                        if not is_external:
                            break

                    if is_external and module.moduleDependencies:
                        # Try to determine which module this file comes from
                        for dep_module_name in dep_modules:
                            dep_module = moduleDict[dep_module_name]
                            for jobExternal in dep_module.pipeJobs:
                                for taskExternal in jobExternal.job.taskList:
                                    if any(re.sub(pattern, "subject_session", str(out_file)) == abstract_path for out_file in taskExternal.outFiles):
                                        source_module = dep_module.moduleName
                                        break
                                if source_module:
                                    break
                            if source_module:
                                break

                    # add to raw input files if it is external but not from any module
                    if is_external and not source_module:
                        source_module = "Raw Files"

                    # Register the file
                    if abstract_path not in file_nodes:
                        node_id = f"file_{len(file_nodes)}"
                        logger.info(f"Adding Input file Node to Module: {file_name}")
                        file_nodes[abstract_path] = {
                            "id": node_id,
                            "name": file_name,
                            "is_external": is_external,
                            "source_module": source_module,
                            "is_output": False,
                            #"sources": [] if is_external else [source_task] if not is_external else [],
                            "sources": [],
                            "destinations": [task_name]
                        }
                    else:
                        if task_name not in file_nodes[abstract_path]["destinations"]:
                            file_nodes[abstract_path]["destinations"].append(task_name)
                        file_nodes[abstract_path]["is_output"] = len(file_nodes[abstract_path]["destinations"]) == 0

                # Register output files
                for out_file in task.outFiles:
                    file_path = str(out_file)
                    # Create abstract file path by replacing subject and session IDs
                    abstract_path = re.sub(pattern, "subject_session", file_path)
                    file_name = os.path.basename(abstract_path)

                    if abstract_path not in file_nodes:
                        node_id = f"file_{len(file_nodes)}"
                        logger.info(f"Adding output file Node to Module: {file_name}")
                        file_nodes[abstract_path] = {
                            "id": node_id,
                            "name": file_name,
                            "is_external": False,
                            "source_module": module.moduleName,
                            "is_output": True,  # Mark as output file
                            "sources": [task_name],
                            "destinations": []
                        }
                    else:
                        if task_name not in file_nodes[abstract_path]["sources"]:
                            file_nodes[abstract_path]["sources"].append(task_name)
                        file_nodes[abstract_path]["is_output"] = len(file_nodes[abstract_path]["destinations"]) == 0

            logger.process(f"Creating subgraph clusters for: {module.moduleName}")
            # Create subgraph clusters for each module
            for module_name, task_nodes in graph_modules.items():
                with G.subgraph(name=f'cluster_{module_name}') as c:
                    # Use a different color for the main module to make it stand out
                    if module_name == module.moduleName:
                        c.attr(label=module_name, style='filled', fillcolor='#d8ebed')
                    else:
                        c.attr(label=module_name, style='filled', fillcolor='#d1c3c0')

                    # # We only need to track task nodes since we're merging job and task nodes
                    # task_nodes = []
                    #
                    # # Identify task nodes
                    # for node in task_nodes:
                    #     if "/" in node:  # This is a task (format: job_name/task_name)
                    #         task_nodes.append(node)

                    # Merge Job and Task nodes
                    for task_name in task_nodes:
                        job_name = task_name.split("/", 1)[0]
                        task_label = task_name.split("/", 1)[1]

                        # Find the job and task objects to get the command
                        job_obj = None
                        task_obj = None
                        for j in module.pipeJobs:
                            if j.name == job_name:
                                job_obj = j
                                for t in j.job.taskList:
                                    if t.name == task_label:
                                        task_obj = t
                                        break
                                break

                        # Get the command if available
                        logger.process(f"Getting commands for: {task_name}")
                        try:
                            command = task_obj.getCommand() if task_obj else "getCommand Failed"
                            command = Helper.clean_bash_command_for_printing(command)
                        except Exception as e:
                            logger.warning(f"Could not get command for {task_obj}: {e}")
                            command = "getCommand Failed"

                        # Format command with line breaks if it's too long (300 char limit)
                        if len(command) > 300:
                            command = command[:297] + "..."
                        # Add line breaks every ~80 characters for readability
                        if len(command) > 80:
                            formatted_command = ""
                            for i in range(0, len(command), 80):
                                if i >= len(command) - 80:
                                    formatted_command += Helper.sanitize_dot_string(command[i:i + 80])
                                else:
                                    formatted_command += Helper.sanitize_dot_string(command[i:i+80]) + """</FONT></TD></TR><TR><TD><FONT POINT-SIZE="8">"""
                            command = formatted_command
                        else:
                            command = Helper.sanitize_dot_string(command)

                        # Create a merged node with HTML-like label
                        merged_label = f"""<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="1">
            <TR><TD><B>{job_name}</B></TD></TR>
            <TR><TD><FONT POINT-SIZE="9">({task_label})</FONT></TD></TR>
            <TR><TD><FONT POINT-SIZE="8">{command}</FONT></TD></TR>
            </TABLE>>"""
                        #logger.process(merged_label)
                        c.node(task_name, label=merged_label, fillcolor='#f0ce7f', shape='box')

                    # Add all files as output nodes to the cluster
                    for file_path, file_info in file_nodes.items():
                        if file_info["source_module"] == module_name:
                            node_id = file_info["id"]
                            # Use different colors for final output files vs intermediate files
                            fill_color = '#63ad82' if file_info["is_output"] else '#78e1e3'
                            c.node(node_id, label=file_info["name"], fillcolor=fill_color, shape='ellipse')

                            # Connect sources to files (only for non-external files)
                            if not file_info["is_external"]:
                                for source in file_info["sources"]:
                                    c.edge(source, node_id)

            logger.process(f"Adding connections between nodes: {module.moduleName}")
            # Add connections between files and their destination tasks
            for file_path, file_info in file_nodes.items():
                node_id = file_info["id"]

                # If the file is external, add it to its module cluster
                if file_info["is_external"] and file_info["source_module"]:
                    # Add the file to its module cluster if not already added
                    with G.subgraph(name=f'cluster_{file_info["source_module"]}') as c:
                        c.node(node_id, label=file_info["name"], fillcolor='#e05334', shape='ellipse')

                # Connect files to their destination tasks
                for dest in file_info["destinations"]:
                    G.edge(node_id, dest)

            logger.process(f"Adding legend for: {module.moduleName}")
            # Create a legend as a subgraph
            with G.subgraph(name='cluster_legend') as legend:
                legend.attr(label='Legend', style='filled', fillcolor='#d1c3c0', nodesep='0.1', ranksep='0.1')

                # Create a merged Job/Task node example for the legend
                merged_label = """<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="1">
            <TR><TD><B>Job</B></TD></TR>
            <TR><TD><FONT POINT-SIZE="9">(Task)</FONT></TD></TR>
            <TR><TD><FONT POINT-SIZE="8">Command</FONT></TD></TR>
            </TABLE>>"""
                legend.node('legend_job_task', label=merged_label, fillcolor='#f0ce7f', shape='box')

                legend.node('legend_external', 'External File', fillcolor='#e05334', shape='ellipse')
                legend.node('legend_intermediate', 'Intermediate File', fillcolor='#78e1e3', shape='ellipse')
                legend.node('legend_output', 'Final Output File', fillcolor='#63ad82', shape='ellipse')
                # add invisible edges to position the legend nodes from left to right
                legend.edge('legend_job_task', 'legend_external', style='invis')
                legend.edge('legend_external', 'legend_intermediate', style='invis')
                legend.edge('legend_intermediate', 'legend_output', style='invis')



            # Create a buffer to catch stderr
            stderr_buffer = io.StringIO()

            try:
                with contextlib.redirect_stderr(stderr_buffer):
                    Gu = G.unflatten(stagger=3, fanout=True)
            except Exception as e:
                logger.logExceptionError("Caught a Python exception:", e)
                logger.warning("Writing dot file for debugging...")
                G.save(f"{output_path}.dot")
                logger.warning(f"Continue without flattening graph.")
            else:
                G = Gu

            # Check if anything was printed to stderr
            stderr_output = stderr_buffer.getvalue()
            if "Error" in stderr_output or "<stdin>" in stderr_output:
                logger.error("External error detected!")
                logger.error(stderr_output)
                logger.warning("Writing dot file for debugging...")
                G.save(f"{output_path}.dot")
                logger.warning(f"Continue without flattening graph.")
            else:
                G = Gu



            # try:
            #     G = G.unflatten(stagger=3, fanout=True)
            # except Exception as e:
            #     logger.warning(f"Could not flatten graph: {e}")
            #     logger.warning("Writing dot file for debugging...")
            #     G.save(f"{output_path}.dot")
            #     logger.warning(f"Continue without flattening graph.")

            logger.process(f"Trying to render graph for: {module.moduleName}")
            # Render the graph
            try:
                # Try to render as PNG first
                G.render(output_path, format='png', cleanup=True)
                final_path = f"{output_path}.png"
                #G.save(f"{output_path}.dot")
            except Exception as e:
                logger.warning(f"Could not render as PNG: {e}")
                try:
                    # Fallback to SVG
                    G.render(output_path, format='svg', cleanup=True)
                    final_path = f"{output_path}.svg"
                except Exception as e2:
                    logger.error(f"Could not render flowchart: {e2}")
                    # Save as DOT file as last resort
                    G.save(f"{output_path}.dot")
                    final_path = f"{output_path}.dot"
            logger.process(f"Flow chart saved to: {final_path}")

            chart_paths.append(output_path)

        return chart_paths

    def _create_all_modules_flow_chart(self, moduleDict, output_path, minimal=False):
        """Create a single flow chart with all modules"""
        from graphviz import Digraph # noqa: F401
        import os
        import re

        # # Create output directory
        # if output_path is None:
        #     output_dir = os.path.join(self.basepaths.pipePath, "flow_charts")
        #     if not os.path.exists(output_dir):
        #         os.makedirs(output_dir)
        #     if minimal:
        #         output_path = os.path.join(output_dir, "all_modules_minimal_flow_chart")
        #     else:
        #         output_path = os.path.join(output_dir, "all_modules_flow_chart")

        # Create output directory if it doesn't exist
        if output_path is None:
            output_dir = os.path.join(moduleDict[list(moduleDict.keys())[0]].basepaths.pipePath, "flow_charts")
            if not os.path.exists(output_dir):
                os.makedirs(output_dir)
            if minimal:
                output_path = os.path.join(output_dir, "all_modules_minimal_flow_chart")
            else:
                output_path = os.path.join(output_dir, "all_modules_flow_chart")

        # Create a directed graph
        if minimal:
            flow_chart_comment = 'Minimal Flow Chart - All Modules'
            G = Digraph(name='all_modules_minimal_flow_chart', comment=flow_chart_comment)
        else:
            flow_chart_comment = 'Complete Flow Chart - All Modules'
            G = Digraph(name='all_modules_flow_chart', comment=flow_chart_comment)

        # Set graph attributes
        G.attr(rankdir='LR', layout='dot')
        G.attr('graph', splines='curved')
        G.attr('graph', nodesep='0.3' if minimal else '0.5', ranksep='0.3' if minimal else '0.5')
        G.attr(label=flow_chart_comment, labelloc='t', fontsize='16', fontname='Arial Bold')

        if minimal:
            # Minimal design attributes
            G.attr('node', shape='box', style='filled', fontname='Arial', fontsize='8')
            G.attr('edge', fontname='Arial', fontsize='6')
        else:
            # Full design attributes
            G.attr('node', shape='box', style='filled', fontname='Arial', fontsize='10')
            G.attr('edge', fontname='Arial', fontsize='8')

        #Graph Modules Setup
        graph_modules = {"Raw Files": []}
        for module in self.processingModules:
            graph_modules[module.moduleName] = []

        #File Nodes Setup
        file_nodes = {}  # Maps file path to node ID

        # Pattern to extract abstract file path (remove subject and session IDs)
        # This pattern matches sub-XXXX_ses-XXXX in file paths
        pattern = r'sub-[^_]+_ses-[^_]+'

        for module in self.processingModules:
            for job in module.pipeJobs:
                job_name = job.name
                # Only add job to its own module's cluster
                #graph_modules[module.moduleName].append(job_name)

                # Process tasks in the job
                task = job.job.taskList[0]
                task_name = f"{job_name}/{task.name}"
                # Only add task to its own module's cluster
                graph_modules[module.moduleName].append(task_name)
                logger.info(f"Adding task to Module: {task_name}")

                # Check if input files come from this module or external
                for in_file in task.inFiles:
                    file_path = str(in_file)
                    # Create abstract file path by replacing subject and session IDs
                    abstract_path = re.sub(pattern, "subject_session", file_path)
                    file_name = os.path.basename(abstract_path)
                    source_module = None

                    # Register the file
                    if abstract_path not in file_nodes:
                        node_id = f"file_{len(file_nodes)}"
                        logger.info(f"Adding Input file Node to Module: {file_name}")
                        file_nodes[abstract_path] = {
                            "id": node_id,
                            "name": file_name,
                            "source_module": source_module,
                            "is_output": False,
                            #"sources": [] if is_external else [source_task] if not is_external else [],
                            "sources": [],
                            "destinations": [task_name]
                        }
                    else:
                        if task_name not in file_nodes[abstract_path]["destinations"]:
                            file_nodes[abstract_path]["destinations"].append(task_name)
                        file_nodes[abstract_path]["is_output"] = len(file_nodes[abstract_path]["destinations"]) == 0

                # Register output files
                for out_file in task.outFiles:
                    file_path = str(out_file)
                    # Create abstract file path by replacing subject and session IDs
                    abstract_path = re.sub(pattern, "subject_session", file_path)
                    file_name = os.path.basename(abstract_path)

                    if abstract_path not in file_nodes:
                        node_id = f"file_{len(file_nodes)}"
                        logger.info(f"Adding output file Node to Module: {file_name}")
                        file_nodes[abstract_path] = {
                            "id": node_id,
                            "name": file_name,
                            "source_module": module.moduleName,
                            "is_output": True,  # Mark as output file
                            "sources": [task_name],
                            "destinations": []
                        }
                    else:
                        if task_name not in file_nodes[abstract_path]["sources"]:
                            file_nodes[abstract_path]["sources"].append(task_name)
                        file_nodes[abstract_path]["is_output"] = len(file_nodes[abstract_path]["destinations"]) == 0

            for file_node in file_nodes.values():
                if file_node.get("source_module") is None:
                    file_node["source_module"] = "Raw Files"

            # Create subgraph clusters for each module
            for module_name, task_nodes in graph_modules.items():
                with G.subgraph(name=f'cluster_{module_name}') as c:
                    #c.attr(rankdir='LR', layout='fdp')
                    # Use a different color for the main module to make it stand out
                    if module_name != "Raw Files":
                        c.attr(label=module_name, style='filled', fillcolor='#d8ebed')
                    else:
                        c.attr(label=module_name, style='filled', fillcolor='#d1c3c0')

                    # Merge Job and Task nodes
                    for task_name in task_nodes:
                        job_name = task_name.split("/", 1)[0]
                        task_label = task_name.split("/", 1)[1]

                        merged_label = job_name
                        if not minimal:
                            # Find the job and task objects to get the command
                            job_obj = None
                            task_obj = None
                            for j in module.pipeJobs:
                                if j.name == job_name:
                                    job_obj = j
                                    for t in j.job.taskList:
                                        if t.name == task_label:
                                            task_obj = t
                                            break
                                    break

                            # Get the command if available
                            try:
                                command = task_obj.getCommand() if task_obj else "getCommand Failed"
                                command = Helper.clean_bash_command_for_printing(command)
                            except Exception as e:
                                logger.warning(f"Could not get command for {task_obj}: {e}")
                                command = "getCommand Failed"

                            # Format command with line breaks if it's too long (300 char limit)
                            if len(command) > 300:
                                command = command[:297] + "..."
                            # Add line breaks every ~80 characters for readability
                            if len(command) > 80:
                                formatted_command = ""
                                for i in range(0, len(command), 80):
                                    if i >= len(command) - 80:
                                        formatted_command += command[i:i + 80]
                                    else:
                                        formatted_command += command[i:i+80] + """</FONT></TD></TR><TR><TD><FONT POINT-SIZE="8">"""
                                command = formatted_command

                            # Create a merged node with HTML-like label
                            merged_label = f"""<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="1">
                    <TR><TD><B>{job_name}</B></TD></TR>
                    <TR><TD><FONT POINT-SIZE="9">({task_label})</FONT></TD></TR>
                    <TR><TD><FONT POINT-SIZE="8">{command}</FONT></TD></TR>
                    </TABLE>>"""
                        #logger.process(merged_label)
                        c.node(task_name, label=merged_label, fillcolor='#f0ce7f', shape='box')

                    # # Add all files as output nodes to the cluster
                    # for file_path, file_info in file_nodes.items():
                    #     if file_info["source_module"] == module_name:
                    #         node_id = file_info["id"]
                    #         # Use different colors for final output files vs intermediate files
                    #         fill_color = '#63ad82' if file_info["is_output"] else '#78e1e3'
                    #         c.node(node_id, label=file_info["name"], fillcolor=fill_color, shape='ellipse')
                    #
                    #         # Connect sources to files (only for non-external files)
                    #         if not file_info["is_external"]:
                    #             for source in file_info["sources"]:
                    #                 c.edge(source, node_id)
                    # Add file nodes
                    for abstract_path, file_info in file_nodes.items():
                        if file_info["source_module"] == module_name:
                            fill_color = '#63ad82' if file_info["is_output"] else '#e05334' if file_info["source_module"] == "Raw Files" else '#78e1e3'
                            if minimal:
                                # Minimal design: files as dots
                                c.node(file_info["id"], label="", shape='circle', style='filled',
                                       fillcolor=fill_color, width='0.1', height='0.1')
                            else:
                                # Full design: files with names
                                c.node(file_info["id"], label=file_info["name"], shape='ellipse',
                                       style=fill_color, fillcolor='orange')
                c.unflatten(stagger=3)

        # Add edges
        for abstract_path, file_info in file_nodes.items():
            # Edges from source tasks to file
            for source_task in file_info["sources"]:
                G.edge(source_task, file_info["id"])

            # Edges from file to destination tasks
            for dest_task in file_info["destinations"]:
                G.edge(file_info["id"], dest_task)

        # Create a legend as a subgraph
        with G.subgraph(name='cluster_legend') as legend:
            legend.attr(label='Legend', style='filled', fillcolor='#d1c3c0', nodesep='0.1', ranksep='0.1')

            # Create a merged Job/Task node example for the legend
            merged_label = """<<TABLE BORDER="0" CELLBORDER="0" CELLSPACING="1">
<TR><TD><B>Job</B></TD></TR>
<TR><TD><FONT POINT-SIZE="9">(Task)</FONT></TD></TR>
<TR><TD><FONT POINT-SIZE="8">Command</FONT></TD></TR>
</TABLE>>"""
            legend.node('legend_job_task', label=merged_label, fillcolor='#f0ce7f', shape='box')

            legend.node('legend_external', 'External File', fillcolor='#e05334', shape='ellipse')
            legend.node('legend_intermediate', 'Intermediate File', fillcolor='#78e1e3', shape='ellipse')
            legend.node('legend_output', 'Final Output File', fillcolor='#63ad82', shape='ellipse')
            # add invisible edges to position the legend nodes from left to right
            legend.edge('legend_job_task', 'legend_external', style='invis')
            legend.edge('legend_external', 'legend_intermediate', style='invis')
            legend.edge('legend_intermediate', 'legend_output', style='invis')

        G = G.unflatten(stagger=3, fanout=True)
        # Render the graph
        try:
            G.render(output_path, format='png', cleanup=True)
            logger.process(f"Flow chart saved to: {output_path}.png")
            return f"{output_path}.png"
        except Exception as e:
            logger.error(f"Error creating flow chart: {str(e)}")
            return None


    def export_module_as_script(self, module_name, output_dir=None):
        """
        Export a ProcessingModule as an executable shell script.

        Args:
            module_name (str): Name of the module to export
            output_dir (str, optional): Directory to save the script. If None, saves to the module's job directory.

        Returns:
            str: Path to the saved script
        """
        # Find the module
        logger.process(f"Exporting module as script: {module_name}")
        target_module = None
        for module in self.processingModules:
            if module.moduleName == module_name:
                target_module = module
                break

        if not target_module:
            logger.error(f"Module {module_name} not found")
            return None

        # Create output directory if it doesn't exist
        if output_dir is None:
            output_dir = os.path.join(target_module.basepaths.pipePath, "module_scripts")

        if not os.path.exists(output_dir):
            os.makedirs(output_dir)

        script_save_path = os.path.join(output_dir, f"{module_name}_script.sh")

        # Collect all input and output files
        all_input_files = set()
        all_output_files = set()
        all_commands = []

        # Build once so we can check efficiently
        existing_command_names = {c['name'] for c in all_commands}

        for job in target_module.pipeJobs:
            for task in job.job.taskList:
                # Add input and output files
                for in_file in task.inFiles:
                    all_input_files.add(str(in_file))
                for out_file in task.outFiles:
                    all_output_files.add(str(out_file))

                # Add command only if unique by name
                cmd_name = f"{job.name}/{task.name}"
                if cmd_name not in existing_command_names:
                   all_commands.append({
                        'name': cmd_name,
                        'command': task.getCommand(),
                        'outputs': [str(of) for of in task.outFiles]
                   })
                   existing_command_names.add(cmd_name)

        #Set some basic path variables:
        base_path_dict = {
            "BIDS_DIR":"PLACEHOLDER_BIDS_DIR",
            "BIDS_PROC_DIR":"PLACEHOLDER_BIDS_PROCESSED_DIR",
            "SCRATCH_DIR":"PLACEHOLDER_SCRATCH_DIR",
            "SUBJECT_DIR":"${BIDS_DIR}/${SUBJECT}",
            "SESSION_DIR":"${SUBJECT_DIR}/${SESSION}",
            "SUBJECT_PROC_DIR":"${BIDS_PROC_DIR}/${SUBJECT}",
            "SESSION_PROC_DIR":"${SUBJECT_PROC_DIR}/${SESSION}"
        }


        # Generate directory and file variables
        dir_vars = self._generate_directory_variables(all_input_files, all_output_files, base_path_dict)
        file_vars = self._generate_file_variables(all_input_files, all_output_files, dir_vars)

        # Extract command executables
        cmd_executables = self._extract_command_executables(all_commands, filePaths=file_vars, dirPaths=dir_vars)

        # Generate the script
        with open(script_save_path, 'w') as f:
            # Shebang and description
            f.write("#!/bin/bash\n\n")
            f.write(f"# Script for {module_name} module\n")
            f.write("#\n")
            f.write("# This script was automatically generated from the mrpipe processing module.\n")
            f.write("# It contains all the commands needed to run the module on a specific subject and session.\n")
            f.write("#\n")
            f.write("# Usage: ./{}_script.sh <subject> <session>\n".format(module_name))
            f.write("#\n")
            f.write("# Before running, you should review and modify the path variables at the beginning\n")
            f.write("# of the script to match your environment.\n")
            f.write("#\n")
            f.write("# The script will:\n")
            f.write("#  1. Check if all required input files exist\n")
            f.write("#  2. Run all commands in the correct order\n")
            f.write("#  3. Check if all expected output files were created\n")
            f.write("#  4. Exit with status 0 if successful, 1 if any errors occurred\n")
            f.write("#\n\n")

            # Input arguments
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Check if subject and session are provided\n")
            f.write('if [ "$#" -lt 2 ]; then\n')
            f.write('    echo "Usage: $0 <subject> <session>"\n')
            f.write('    exit 1\n')
            f.write('fi\n\n')
            f.write('SUBJECT="$1"\n')
            f.write('SESSION="$2"\n\n')

            # Define base path variables
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Define base path variables - MODIFY THESE TO MATCH YOUR ENVIRONMENT\n")
            f.write('BIDS_DIR="PLACEHOLDER_BIDS_DIR"\n')
            f.write('BIDS_PROC_DIR="PLACEHOLDER_BIDS_PROCESSED_DIR"\n')
            f.write('SCRATCH_DIR="PLACEHOLDER_SCRATCH_DIR"\n')
            # f.write('PIPE_DIR="${BIDS_DIR}/pipe"\n')
            f.write('SUBJECT_DIR="${BIDS_DIR}/${SUBJECT}"\n')
            f.write('SESSION_DIR="${SUBJECT_DIR}/${SESSION}"\n\n')
            f.write('SUBJECT_PROC_DIR="${BIDS_PROC_DIR}/${SUBJECT}"\n')
            f.write('SESSION_PROC_DIR="${SUBJECT_PROC_DIR}/${SESSION}"\n\n')

            # Add script and function variables to script:
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Define function variables\n")
            logger.process(str(cmd_executables))
            functions = set([cmd["function_var"] + "_FUNC=" + cmd["function"] + "\n" for cmd in cmd_executables.values() if cmd["function_var"]])
            for function in functions:
                f.write(function)
            f.write('\n')
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Define script variables\n")
            scripts = set([cmd["script_var"]+"_PATH="+cmd["script_part"]+"\n" for cmd in cmd_executables.values() if cmd["script_part"]])
            for script in scripts:
                f.write(script)
            f.write('\n')

            # Define directory variables hierarchically
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Define directory variables\n")

            # Skip BASE_DIR and SCRATCH_DIR which are already defined
            for var_name, dir_path in dir_vars.values():
                f.write(var_name + "=" + dir_path + "\n")
            f.write('\n')

            # Define file variables
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Define INPUT file variables\n")
            input_file_vars = []

            for file_path, file_info in file_vars.items():
                if file_info['isExternalInputFile']:
                    var_name = file_info['var_name']
                    dir_var = file_info['dir_var']
                    file_name = file_info['file_name']

                    # Replace subject and session in the file name
                    file_name = self._path_to_variable(file_name)

                    # Define the file variable - ensure no nested curly braces
                    f.write(var_name + '="${' + dir_var + '}/' + file_name + '"\n')

                    # Add to appropriate list for checking later
                    input_file_vars.append(var_name)
            f.write('\n\n')

            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Define output / Intermediate file variables\n")
            output_file_vars = []

            for file_path, file_info in file_vars.items():
                if not file_info['isExternalInputFile']:
                    var_name = file_info['var_name']
                    dir_var = file_info['dir_var']
                    file_name = file_info['file_name']

                    # Replace subject and session in the file name
                    file_name = self._path_to_variable(file_name)

                    # Define the file variable - ensure no nested curly braces
                    f.write(var_name + '="${' + dir_var + '}/' + file_name + '"\n')

                    # Add to appropriate list for checking later
                    output_file_vars.append(var_name)
            f.write('\n')


            # Create directories if they don't exist
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Create directories if they don't exist\n")
            f.write('for dir_var in \\\n')
            for var_name in [v for v, p in dir_vars.values() if v not in ["BASE_DIR", "SCRATCH_DIR"]]:
                f.write(f'    ${{{var_name}}} \\\n')
            f.write('; do\n')
            f.write('    if [ ! -d "$dir_var" ]; then\n')
            f.write('        mkdir -p "$dir_var"\n')
            f.write('    fi\n')
            f.write('done\n\n')

            # Check if input files exist using a for loop
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Check if input files exist\n")
            f.write('INPUT_FILES=(\n')
            for var_name in input_file_vars:
                f.write(f'    "${{{var_name}}}"\n')
            f.write(')\n\n')

            f.write('for file in "${INPUT_FILES[@]}"; do\n')
            f.write('    if [ ! -f "$file" ]; then\n')
            f.write('        echo "ERROR: Input file $file not found."\n')
            f.write('        exit 1\n')
            f.write('    fi\n')
            f.write('done\n\n')

            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Execute commands\n")
            for cmd_name, cmd_dict in cmd_executables.items():
                # Build per-command output list
                f.write("\n# Setup for running command: " + cmd_name + "\n")
                f.write('ALL_OUT_EXIST=0\n')
                f.write("CMD_OUTPUTS=(\n")
                if cmd_dict.get("output_vars"):
                    for ov in cmd_dict["output_vars"]:
                        f.write(f'    "${{{ov}}}"\\n')
                f.write(")\n")
                f.write('if [ ${#CMD_OUTPUTS[@]} -gt 0 ]; then\n')
                f.write('    ALL_OUT_EXIST=1\n')
                f.write('    for of in "${CMD_OUTPUTS[@]}"; do\n')
                f.write('        if [ ! -f "$of" ]; then\n')
                f.write('            ALL_OUT_EXIST=0\n')
                f.write('            break\n')
                f.write('        fi\n')
                f.write('    done\n')
                f.write('fi\n')
                f.write('if [ $ALL_OUT_EXIST -eq 1 ]; then\n')
                f.write(f'    echo "Skipping {cmd_name}: all outputs exist."\n')
                #f.write('        continue\n')
                f.write('else\n')
                f.write(f"    echo \"Running {cmd_name}...\"\n")
                command = "${" + cmd_dict["function_var"] + "}"
                if cmd_dict["script_var"]:
                    command += " " + "${" + cmd_dict["script_var"] + "}"
                command += " " + " ".join(cmd_dict["arguments"])
                f.write(f"    {command}\n")
                f.write('    if [ $? -ne 0 ]; then\n')
                f.write(f'       echo "ERROR: Command {cmd_name} failed."\n')
                f.write('        exit 1\n')
                f.write('    fi\n\n')
                f.write('fi\n')



            # Check if output files exist using a for loop
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Check if output files exist\n")
            f.write('OUTPUT_FILES=(\n')
            for var_name in output_file_vars:
                f.write(f'    "${{{var_name}}}"\n')
            f.write(')\n\n')

            f.write('EXIT_STATUS=0\n')
            f.write('for file in "${OUTPUT_FILES[@]}"; do\n')
            f.write('    if [ ! -f "$file" ]; then\n')
            f.write('        echo "ERROR: Expected output file $file not found."\n')
            f.write('        EXIT_STATUS=1\n')
            f.write('    else\n')
            f.write('        echo "Output file $file exists."\n')
            f.write('    fi\n')
            f.write('done\n\n')

            # Exit with appropriate status
            f.write("# ------------------------------------------------------------------------\n")
            f.write("# Exit with appropriate status\n")
            f.write('if [ $EXIT_STATUS -ne 0 ]; then\n')
            f.write('    echo "Module execution failed."\n')
            f.write('    exit 1\n')
            f.write('else\n')
            f.write('    echo "Module execution completed successfully."\n')
            f.write('    exit 0\n')
            f.write('fi\n')

        # Make the script executable
        os.chmod(script_save_path, 0o755)

        logger.process(f"Script saved to: {script_save_path}")
        return script_save_path

    def _path_to_variable(self, path_str):
        """
        Convert a path string to a variable-based path for the shell script.

        Args:
            path_str (str): The path string to convert

        Returns:
            str: The converted path using variables
        """
        # Replace common path components with variables
        path_str = str(path_str)

        # Replace base paths with variables
        if self.pathBase:
            if str(self.pathBase.basePath) in path_str:
                path_str = path_str.replace(str(self.pathBase.basePath), '${BASE_DIR}')
            if str(self.pathBase.scratch) in path_str:
                path_str = path_str.replace(str(self.pathBase.scratch), '${SCRATCH_DIR}')
            if str(self.pathBase.bidsPath) in path_str:
                path_str = path_str.replace(str(self.pathBase.bidsPath), '${SUBJECT_DIR}')
            if str(self.pathBase.pipePath) in path_str:
                path_str = path_str.replace(str(self.pathBase.pipePath), '${PIPE_DIR}')

        # Also try simple replacements for paths that might not be caught above # dunno what for.
        # path_str = path_str.replace('/bids/', '/${SUBJECT_DIR}/')
        # path_str = path_str.replace('/pipe/', '/${PIPE_DIR}/')

        # Replace subject and session with variables
        for subject in self.subjects:
            if subject.id in path_str:
                path_str = path_str.replace(subject.id, '${SUBJECT}')

            for session in subject.sessions:
                if session.name in path_str:
                    path_str = path_str.replace(session.name, '${SESSION}')

        return path_str

    def _extract_command_executables(self, commands, dirPaths: Dict, filePaths: Dict):
        """
        Extract command executables from commands.

        Args:
            commands (list): List of command dictionaries
            dirPaths (dict): Dict of directory paths produced by _generate_directory_variables()
            filePaths (dict): Dict of file paths produced by _generate_file_variables()

        Returns:
            dict: Dictionary mapping command names to their executables
        """
        executables = {}

        subjectIDs = [subject.id for subject in self.subjects]
        sessionIDs = [session.name for subject in self.subjects for session in subject.sessions]

        for cmd in commands:

            cmd_call = Helper.replace_strings(cmd['command'], subjectIDs, '${SUBJECT}')
            cmd_call = Helper.replace_strings(cmd_call, sessionIDs, '${SESSION}')

            cmd_name = Helper.sanitize_bash_var_string(cmd['name'])
            call_parts = cmd_call.split()

            # Map outputs of this command to file variable names if available
            output_vars_potential = []
            output_vars = []
            for out_path in cmd.get('outputs', []) or []:
                out_path = Helper.replace_strings(out_path, subjectIDs, '${SUBJECT}')
                out_path = Helper.replace_strings(out_path, sessionIDs, '${SESSION}')
                output_vars_potential.append(out_path)
                # if out_path in filePaths:
                #     output_vars.append(filePaths[out_path]['var_name'])

            # Split command call into parts
            script_path = ""
            arguments = []
            if len(call_parts) == 0:
                return None
            elif len(call_parts) == 1:
                function = call_parts[0]
            elif len(call_parts) > 1:
                if call_parts[1].endswith('.sh') or call_parts[1].endswith('.py') or call_parts[1].endswith('.R'):
                    script_path = call_parts[1]
                if script_path:
                    function = call_parts[0]
                    arguments = call_parts[2:]
                else:
                    function = call_parts[0]
                    arguments = call_parts[1:]
            else:
                function = "FunctionEmptyError"

            output_file_vars = []
            # replace file paths in arguments:
            for i, arg in enumerate(arguments):
                logger.debug("looking at file: " + arg + " in :\n" + "\n".join(filePaths.keys()))
                while any([filePath in arg for filePath in filePaths.keys()]):
                    best_fit = None
                    best_fit_score = 0
                    prev = arg
                    for filePath in filePaths.keys():
                        fit_score = Helper.comp_string_overlap(filePath, arg)
                        logger.debug("overlap:" + str(fit_score))
                        if fit_score > best_fit_score and filePath in arg:
                            logger.info("found new overlap:" + str(fit_score))
                            best_fit = filePath
                            best_fit_score = fit_score
                    if best_fit is not None:
                        arg = Helper.replace_strings(arg, [best_fit], "${" + filePaths[best_fit]["var_name"] + "}")
                        arguments[i] = arg
                        if best_fit in output_vars_potential:
                            output_vars.append(filePaths[best_fit]["var_name"])
                    if arg == prev:
                        break

            # replace dirs paths in arguments:
            for i, arg in enumerate(arguments):
                while any([dirPath in arg for dirPath in dirPaths.keys()]):
                    best_fit = None
                    best_fit_score = 0
                    prev = arg
                    for dirPath in dirPaths.keys():
                        fit_score = Helper.comp_string_overlap(dirPath, arg)
                        if fit_score > best_fit_score and dirPath in arg:
                            logger.info("found new overlap:" + str(fit_score))
                            best_fit = dirPath
                            best_fit_score = fit_score
                    if best_fit is not None:
                        arg = Helper.replace_strings(arg, [best_fit], "${" + dirPaths[best_fit][0] + "}")
                        arguments[i] = arg
                    if arg == prev:
                        break

            # # replace file paths and dirs in arguments:
            # for i, arg in enumerate(arguments):
            #     for file in dirPaths.keys():
            #         if file == arg:
            #             arguments[i] = "${" + dirPaths[file][0] + "}"

            function_var = Helper.sanitize_bash_var_string(function, basename=True)
            script_var = Helper.sanitize_bash_var_string(script_path, basename=True)



            command = {
                "name": cmd_name,
                "fullCommand": cmd['command'],
                "script_part": script_path,
                "script_var": script_var,
                "function": function,
                "function_var": function_var,
                "arguments": arguments,
                "output_vars": output_vars
                       }
            executables[cmd_name] = command

        return executables

    def _generate_directory_variables(self, all_input_files, all_output_files, base_path_dict):
        """
        Generate hierarchical directory variables from input and output files.

        Args:
            all_input_files (set): Set of input file paths
            all_output_files (set): Set of output file paths

        Returns:
            dict: Dictionary mapping directory paths to variable names
        """
        all_files = list(all_input_files) + list(all_output_files)
        directories = set()


        subjectIDs = [subject.id for subject in self.subjects]
        sessionIDs = [session.name for subject in self.subjects for session in subject.sessions]

        all_files = [Helper.replace_strings(file, subjectIDs, '${SUBJECT}') for file in all_files]
        all_files = [Helper.replace_strings(file, sessionIDs, '${SESSION}') for file in all_files]

        # Extract all directories from file paths
        for file_path in all_files:
            dir_path = os.path.dirname(file_path)
            if dir_path:
                directories.add(dir_path)

        # Sort directories by depth (shortest first)
        sorted_dirs = sorted(directories, key=lambda x: len(x.split('/')))


        # BASE_DIR and SCRATCH_DIR are defined at the top level
        # if self.pathBase:
        #     dir_vars[str(self.pathBase.basePath)] = "BASE_DIR"
        #     dir_vars[str(self.pathBase.scratch)] = "SCRATCH_DIR"

        dir_vars = {
            #str(self.pathBase.basePath): ("Base_dir", str(self.pathBase.basePath)),
            str(self.pathBase.bidsPath): ("BIDS_Dir", "/path/to/bids", None),
            str(self.pathBase.bidsProcessedPath): ("BIDS_Processed_Dir", "/path/to/bids_processed", None),
            str(self.pathBase.bidsStatisticsPath): ("BIDS_Statistics_Dir", "/path/to/bids_statistics", None),
            str(self.pathBase.qcPath): ("BIDS_QC_Dir", "/path/to/bids_qc", None)
        }

        base_dir_elements = str(self.pathBase.basePath).split('/')

        # Process other directories
        for dir_path in sorted_dirs:
            # Skip if already processed
            if dir_path in dir_vars.keys():
                continue

            # Find parent directory that's already in dir_vars
            overlap = 0
            parent = None
            for parent_dir, parent_var_tuple in dir_vars.items():
                overlap_iter = Helper.comp_string_overlap(parent_dir, dir_path)
                if parent_dir in dir_path and overlap_iter > overlap:
                    logger.info("found new overlap:" + str(overlap))
                    parent = parent_dir
                    overlap = overlap_iter

            parts = dir_path.split('/')
            parts_clean = [Helper.remove_strings(part, ['${SUBJECT}', '${SESSION}', base_dir_elements]) for part in parts]

            var_name = "_".join(parts_clean) + "_DIR"
            var_name = Helper.sanitize_bash_var_string(var_name)
            dir_vars[dir_path] = (var_name, dir_path, parent)

        for dir_var, dir_tuple in dir_vars.items():
            if dir_tuple[2] is not None:
                rel_path = dir_tuple[1]
                rel_path = rel_path.replace(dir_tuple[2], "${" + dir_vars[dir_tuple[2]][0] + "}")
                dir_vars[dir_var] = (dir_tuple[0], rel_path, dir_tuple[2])

        for dir_var, dir_tuple in dir_vars.items():
            dir_vars[dir_var] = (Helper.sanitize_bash_var_string(dir_tuple[0]), dir_tuple[1])

        return dir_vars

    def _generate_file_variables(self, all_input_files, all_output_files, dir_vars):
        """
        Generate file variables based on directory variables.

        Args:
            all_input_files (set): Set of input file paths
            all_output_files (set): Set of output file paths
            dir_vars (dict): Dictionary mapping directory paths to variable names

        Returns:
            dict: Dictionary mapping file paths to variable names
        """
        file_vars = {}

        subjectIDs = [subject.id for subject in self.subjects]
        sessionIDs = [session.name for subject in self.subjects for session in subject.sessions]

        all_input_files = [Helper.replace_strings(file, subjectIDs, '${SUBJECT}') for file in all_input_files]
        all_input_files = [Helper.replace_strings(file, sessionIDs, '${SESSION}') for file in all_input_files]

        all_output_files = [Helper.replace_strings(file, subjectIDs, '${SUBJECT}') for file in all_output_files]
        all_output_files = [Helper.replace_strings(file, sessionIDs, '${SESSION}') for file in all_output_files]

        all_files = list(all_input_files) + list(all_output_files)

        for file_path in all_files:
            dir_path = os.path.dirname(file_path)
            file_name = os.path.basename(file_path)
            original_file_name = file_name
            isExternalInputFile = file_path not in all_output_files

            # Find the directory variable for this file
            dir_var = None
            for d_path, d_var in dir_vars.items():
                if dir_path == d_path:
                    dir_var = d_var[0]
                    break

            if dir_var:
               # For the variable name, remove subject/session patterns
                var_name_base = original_file_name
                var_name_base = Helper.remove_strings(os.path.basename(var_name_base), ['${SUBJECT}', '${SESSION}', ".nii", ".gz"])

                # Clean up the file name for use as a variable
                var_name = var_name_base.replace('.', '_').replace('-', '_').upper() + "_FILE"
                # Remove any double underscores that might have been created
                var_name = re.sub(string=var_name, pattern=r'_+', repl='_')
                # Remove leading/trailing underscores
                var_name = var_name.strip('_')

                # Add to file_vars
                file_vars[file_path] = {
                    'var_name': var_name,
                    'dir_var': dir_var,
                    'file_name': file_name,
                    'isExternalInputFile' : isExternalInputFile
                }

        return file_vars

    def export_all_modules_as_scripts(self, output_dir=None):
        """
        Export all ProcessingModules as executable shell scripts.

        Args:
            output_dir (str, optional): Directory to save the scripts. If None, saves to each module's job directory.

        Returns:
            list: Paths to the saved scripts
        """
        script_paths = []
        for module in self.processingModules:
            script_path = self.export_module_as_script(module.moduleName, output_dir)
            if script_path:
                script_paths.append(script_path)

        return script_paths

    def export_scan_inventory(self):
        """Create per-modality CSV files listing available scans and metadata.
        Output directory: <base>/data_bids_statistics/scan_inventory
        """
        logger.process("Exporting scan inventory (per modality).", headline=True)
        # Prepare output directory
        outdir = self.pathBase.qcPath.join("scan_inventory", isDirectory=True)
        outdir.create()

        modality_rows = {}

        # Lazy imports to avoid hard dependency if not needed
        try:
            import nibabel as nib  # noqa: F401
            from nibabel.orientations import aff2axcodes  # noqa: F401
            nib_available = True
        except Exception:
            nib_available = False

        def _nifti_info(image_path):
            info = {
                "voxel_size_x": None,
                "voxel_size_y": None,
                "voxel_size_z": None,
                "voxel_size_t": None,
                "image_size_x": None,
                "image_size_y": None,
                "image_size_z": None,
                "image_size_t": None,
                "image_size": None,
                "slope": None,
                "intercept": None,
                "data_type": None,
                "orientation": None,
                "descrip": None,
                "aux_file": None,
            }
            if not nib_available or image_path is None:
                return info
            try:
                import nibabel as nib
                from nibabel.orientations import aff2axcodes
                img = nib.load(str(image_path))
                hdr = img.header
                zooms = hdr.get_zooms()
                image_size = hdr.get_data_shape()
                if len(zooms) == 3:
                    info["voxel_size_x"], info["voxel_size_y"], info["voxel_size_z"] = zooms[0], zooms[1], zooms[2]
                elif len(zooms) == 4:
                    info["voxel_size_x"], info["voxel_size_y"], info["voxel_size_z"], info["voxel_size_t"] = zooms[0], zooms[1], zooms[2], zooms[3]

                if len(image_size) == 3:
                    info["image_size_x"], info["image_size_y"], info["image_size_z"] = image_size[0], image_size[1], image_size[2]
                elif len(image_size) == 4:
                    info["image_size_x"], info["image_size_y"], info["image_size_z"], info["image_size_t"] = image_size[0], image_size[1], image_size[2], image_size[3]
                # scl_slope and scl_inter may not always be present; nibabel returns numpy arrays/values
                try:
                    info["slope"] = float(hdr.get("scl_slope", 1.0))
                except Exception:
                    pass
                try:
                    info["intercept"] = float(hdr.get("scl_inter", 0.0))
                except Exception:
                    pass
                try:
                    info["data_type"] = str(hdr.get_data_dtype())
                except Exception:
                    pass
                try:
                    info["orientation"] = "".join(list(aff2axcodes(img.affine)))
                except Exception:
                    pass
                # descrip/aux_file are stored as byte arrays
                try:
                    d = hdr.get("descrip")
                    if d is not None:
                        info["descrip"] = d.tobytes().decode(errors="ignore").strip("\x00") if hasattr(d, "tobytes") else str(d)
                except Exception:
                    pass
                try:
                    a = hdr.get("aux_file")
                    if a is not None:
                        info["aux_file"] = a.tobytes().decode(errors="ignore").strip("\x00") if hasattr(a, "tobytes") else str(a)
                except Exception:
                    pass
            except Exception as e:
                logger.debug(f"Failed reading NIfTI header for {image_path}: {e}")
            return info

        def _build_row(subject, session, modality_name, series_component, iwsc):
            items = []  # tuples of (series_component, ImageWithSideCar, extra)
            # for series_component, iwsc in bids.__dict__.items():
            if isinstance(iwsc, ImageWithSideCar):
                if iwsc.modality == "rsfmri":
                    items.append((series_component, iwsc, {
                        "hasSliceTiming": iwsc.hasAttribute("SliceTiming"),
                    }))

                else:
                    items.append((series_component, iwsc, {}))
            elif isinstance(iwsc, MEGRESeries):
                # add magnitude and phase series separately
                for mag in getattr(iwsc, "magnitude", []) or []:
                    items.append(("magnitude", mag, {"EchoTime": mag.getAttribute("EchoTime")}))
                for pha in getattr(iwsc, "phase", []) or []:
                    items.append(("phase", pha, {"EchoTime": pha.getAttribute("EchoTime")}))
            elif isinstance(iwsc, DWISeries):
                items.append(("PrincipleDirection", iwsc.image, {
                    "diffShemeExact": "; ".join([f"{int(k)}x{v}" for k, v in Counter(iwsc.diffShemeExact).items()]),
                    "diffShemeRounded": "; ".join([f"{int(k)}x{v}" for k, v in Counter(iwsc.diffShemeRounded).items()]),
                    "image_encoding_direction": iwsc.image_encoding_direction,
                    "is_multishell": iwsc.is_multishell,
                    "is_fullshell": iwsc.is_fullshell,
                    "is_shelled": iwsc.is_shelled,
                    "contains_b0": iwsc.contains_b0,
                    "is_non_gaussian": iwsc.is_non_gaussian,
                    "nb0s": iwsc.nb0s,
                    "totalReadoutTime": iwsc.TotalReadoutTime,
                }))
                iwsc.render_rotation_self(session.subjectPaths.dwi.meta_QC.shellVisMp4)
                if iwsc.image_reverse:
                    items.append(("ReverseDirection", iwsc.image_reverse, {
                        "diffShemeExact_reverse": "; ".join([f"{int(k)}x{v}" for k, v in Counter(iwsc.diffShemeExact_reverse).items()]),
                        "diffShemeRounded_reverse": "; ".join([f"{int(k)}x{v}" for k, v in Counter(iwsc.diffShemeRounded_reverse).items()]),
                        "image_encoding_direction_reverse": iwsc.image_encoding_direction_reverse,
                        "is_fullshell_reverse": iwsc.is_fullshell_reverse,
                        "contains_b0_reverse": iwsc.contains_b0_reverse,
                        "is_non_gaussian_reverse": iwsc.is_non_gaussian_reverse,
                        "nb0s_reverse": iwsc.nb0s_reverse,
                        "totalReadoutTime_reverse": iwsc.TotalReadoutTime_reverse,
                    }))




            if not items:
                return None

            rows = []
            for series_component, iwsc, extra in items:
                if iwsc is None:
                    continue
                img_path = str(iwsc.imagePath) if iwsc.imagePath is not None else None
                json_path = str(iwsc.jsonPath) if iwsc.jsonPath is not None else None

                header_info = _nifti_info(iwsc.imagePath if hasattr(iwsc, "imagePath") else None)
                # json_info = _json_attrs(iwsc)

                row = {
                    "subject": subject.id,
                    "session": session.name,
                    "modality": modality_name,
                    "series_component": series_component,
                    "echo_time": extra.get("EchoTime") if extra else iwsc.getAttribute("EchoTime", suppressWarning=True),
                    "image_path": img_path,
                    "json_path": json_path,
                    # Header fields
                    **header_info,
                    # Selected JSON fields (BIDS-compatible)
                    "MagneticFieldStrength": iwsc.getAttribute("MagneticFieldStrength", suppressWarning=True),
                    "Manufacturer": iwsc.getAttribute("Manufacturer", suppressWarning=True),
                    "ManufacturersModelName": iwsc.getAttribute("ManufacturersModelName") or iwsc.getAttribute("ManufacturerModelName", suppressWarning=True),
                    "DeviceSerialNumber": iwsc.getAttribute("DeviceSerialNumber", suppressWarning=True),
                    "StationName": iwsc.getAttribute("StationName", suppressWarning=True),
                    "InstitutionName": iwsc.getAttribute("InstitutionName", suppressWarning=True),
                    "InstitutionAddress": iwsc.getAttribute("InstitutionAddress", suppressWarning=True) or iwsc.getAttribute("InstitutionalDepartmentName", suppressWarning=True),
                    "InstitutionalDepartmentName": iwsc.getAttribute("InstitutionalDepartmentName", suppressWarning=True),
                    "SoftwareVersions": iwsc.getAttribute("SoftwareVersions", suppressWarning=True),
                    "SequenceName": iwsc.getAttribute("SequenceName", suppressWarning=True),
                    "SeriesDescription": iwsc.getAttribute("SeriesDescription", suppressWarning=True),
                    "ProtocolName": iwsc.getAttribute("ProtocolName", suppressWarning=True),
                    "ScanningSequence": iwsc.getAttribute("ScanningSequence", suppressWarning=True),
                    "SequenceVariant": iwsc.getAttribute("SequenceVariant", suppressWarning=True),
                    "ScanOptions": iwsc.getAttribute("ScanOptions", suppressWarning=True),
                    "ReceiveCoilName": iwsc.getAttribute("ReceiveCoilName", suppressWarning=True),
                    "CoilString": iwsc.getAttribute("CoilString", suppressWarning=True),
                    "FlipAngle": iwsc.getAttribute("FlipAngle", suppressWarning=True),
                    "RepetitionTime": iwsc.getAttribute("RepetitionTime", suppressWarning=True),
                    "InversionTime": iwsc.getAttribute("InversionTime", suppressWarning=True),
                    "PhaseEncodingDirection": iwsc.getAttribute("PhaseEncodingDirection", suppressWarning=True),
                }
                rows.append(row | extra)
            return rows

        # tasks = []
        # for subject in self.subjects:
        #     for session in subject.sessions:
        #         sp = session.subjectPaths
        #         for modality_name, pathdict in sp.__dict__.items():
        #             ...
        #             for series_component, iwsc, extra in items:
        #                 tasks.append((subject, session, modality_name, series_component, iwsc, extra))


        # Iterate over subjects/sessions and collect tasks
        tasks = []
        for subject in self.subjects:
            for session in subject.sessions:
                sp = session.subjectPaths
                for modality_name, pathdict in sp.__dict__.items():
                    if modality_name.startswith("__") or modality_name in ["path_yaml", "pathsConfigured"]:
                        continue
                    if not pathdict:
                        continue
                    if not hasattr(pathdict, "bids"):
                        continue
                    bids = getattr(pathdict, "bids", None)
                    if bids is None:
                        continue
                    for imageName, iwsc in bids.__dict__.items():
                        tasks.append((subject, session, modality_name, imageName, iwsc))

        with ThreadPoolExecutor(max_workers=16) as pool:
            futures = [
                pool.submit(
                    _build_row,
                    subject, session, modality_name,
                    series_component, iwsc
                )
                for (subject, session, modality_name, series_component, iwsc) in tasks
            ]

            for fut, (subject, session, modality_name, series_component, iwsc) in tqdm(
                    zip(futures, tasks),
                    total=len(tasks)
            ):
                row = fut.result()
                if row:
                    for el in row:
                        modality_rows.setdefault(modality_name, []).append(el)

        # Write CSVs per modality
        for modality, rows in modality_rows.items():
            try:
                df = pd.DataFrame(rows)
                outfile = outdir.join(f"{modality}_scans.csv")
                df.to_csv(str(outfile), index=False)
                logger.process(f"Wrote scan inventory for {modality} to {outfile}")
            except Exception as e:
                logger.error(f"Failed writing scan inventory for {modality}: {e}")
    
    def run_file_completness_check(self):
        logger.process("Scanning jobs...", headline=True)
        from mrpipe.meta.MissingFilesDB import run, open_db, save_task_result
        with open_db(self.pathBase.missing_files_DB) as con:
            for i in tqdm(range(len(self.jobList))):
                curJob = self.jobList[i]
                for task in curJob.job.taskList:
                    save_task_result(
                        module=curJob.moduleName,
                        node=curJob.name,
                        subject=task.subjectName,
                        session=task.sessionName,
                        missing_files=task.get_list_of_missing_outfiles(),
                        n_expected=task.get_number_of_outfiles(),
                        con=con
                    )

        logger.process(f"Creating Report", headline=True)
        run(cmd="report",
        db=self.pathBase.missing_files_DB,
        out=self.pathBase.missing_files_report,
        max_files_per_task=30,
        max_files_total=200_000)
        logger.process(f"Wrote report to: {self.pathBase.missing_files_report}", headline=True)
    
    def __str__(self):
        return "\n".join([job.name for job in self.jobList])


