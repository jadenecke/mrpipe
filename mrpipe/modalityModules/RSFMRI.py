

from mrpipe.modalityModules.ProcessingModule import ProcessingModule
from functools import partial
from mrpipe.schedueler.PipeJob import PipeJob
from mrpipe.schedueler import Scheduler


class RSFMRI_base_withT1w(ProcessingModule):
    requiredModalities = ["T1w", "rsfmri"]
    moduleDependencies = ["T1w_base"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # create Partials to avoid repeating arguments in each job step:
        PipeJobPartial = partial(PipeJob, basepaths=self.basepaths, moduleName=self.moduleName)
        SchedulerPartial = partial(Scheduler.Scheduler, cpusPerTask=2, cpusTotal=self.inputArgs.ncores,
                                   memPerCPU=2, minimumMemPerNode=4, partition=self.inputArgs.partition)


    def setup(self) -> bool:
        self.addPipeJobs()
        return True


class RSFMRI_ToT1wMNI_1mm(ProcessingModule):
    requiredModalities = ["T1w", "rsfmri"]
    moduleDependencies = ["RSFMRI_base_withT1w", "T1w_SynthSeg"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # create Partials to avoid repeating arguments in each job step:
        PipeJobPartial = partial(PipeJob, basepaths=self.basepaths, moduleName=self.moduleName)
        SchedulerPartial = partial(Scheduler.Scheduler, cpusPerTask=2, cpusTotal=self.inputArgs.ncores,
                                   memPerCPU=2, minimumMemPerNode=4, partition=self.inputArgs.partition)



    def setup(self) -> bool:
        self.addPipeJobs()
        return True


class RSFMRI_ToT1wMNI_1p5mm(ProcessingModule):
    requiredModalities = ["T1w", "rsfmri"]
    moduleDependencies = ["RSFMRI_base_withT1w", "T1w_1p5mm"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # create Partials to avoid repeating arguments in each job step:
        PipeJobPartial = partial(PipeJob, basepaths=self.basepaths, moduleName=self.moduleName)
        SchedulerPartial = partial(Scheduler.Scheduler, cpusPerTask=2, cpusTotal=self.inputArgs.ncores,
                                   memPerCPU=2, minimumMemPerNode=4, partition=self.inputArgs.partition)



    def setup(self) -> bool:
        self.addPipeJobs()
        return True


class RSFMRI_ToT1wMNI_2mm(ProcessingModule):
    requiredModalities = ["T1w", "rsfmri"]
    moduleDependencies = ["RSFMRI_base_withT1w", "T1w_2mm"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # create Partials to avoid repeating arguments in each job step:
        PipeJobPartial = partial(PipeJob, basepaths=self.basepaths, moduleName=self.moduleName)
        SchedulerPartial = partial(Scheduler.Scheduler, cpusPerTask=2, cpusTotal=self.inputArgs.ncores,
                                   memPerCPU=2, minimumMemPerNode=4, partition=self.inputArgs.partition)


    def setup(self) -> bool:
        self.addPipeJobs()
        return True


class RSFMRI_ToT1wMNI_3mm(ProcessingModule):
    requiredModalities = ["T1w", "rsfmri"]
    moduleDependencies = ["RSFMRI_base_withT1w", "T1w_3mm"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # create Partials to avoid repeating arguments in each job step:
        PipeJobPartial = partial(PipeJob, basepaths=self.basepaths, moduleName=self.moduleName)
        SchedulerPartial = partial(Scheduler.Scheduler, cpusPerTask=2, cpusTotal=self.inputArgs.ncores,
                                   memPerCPU=2, minimumMemPerNode=4, partition=self.inputArgs.partition)



    def setup(self) -> bool:
        self.addPipeJobs()
        return True
