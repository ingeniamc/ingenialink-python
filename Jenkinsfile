@Library('cicd-lib@d1aacf6a263da0e5d6dfcd84a14e7855ba40e101') _

import python.VEnvManager
import python.VirtualEnvironment
import pytest.PyTestManager
import pytest.PyTestParams
import pytest.TestGroup
import pytest.TestSession
import utils.BuildParamUtils

def SW_NODE = "windows-slave"
def ECAT_NODE = "ecat-test"
def ECAT_NODE_LOCK = "test_execution_lock_ecat"
def CAN_NODE = "canopen-test"
def CAN_NODE_LOCK = "test_execution_lock_can"

def LIN_DOCKER_IMAGE = "ingeniacontainers.azurecr.io/docker-python:1.8"
def WIN_DOCKER_IMAGE = "ingeniacontainers.azurecr.io/win-python-builder:1.9"

def WIN_DOCKER_TMP_PATH = "C:\\Users\\ContainerAdministrator\\ingenialink_python"
def LIN_DOCKER_TMP_PATH = "/tmp/ingenialink_python"

def ARM64_NODE = 'arm64-worker'
def ARM64_MANYLINUX_IMAGE = 'quay.io/pypa/manylinux_2_28_aarch64'
def ARM64_DOCKER_TMP_PATH = '/tmp/ingenialink_python_arm64'
def ARM64_PYTHON_BIN = '/opt/python/cp311-cp311/bin'
def ARM64_PYTHON_EXECUTABLE = "${ARM64_PYTHON_BIN}/python"

def DEFAULT_PYTHON_VERSION = "3.11"
def ALL_PYTHON_VERSIONS = ["3.11", "3.12", "3.13", "3.14"] as Set
def PYTHON_VERSION_MIN = "3.11"
def PYTHON_VERSION_MAX = "3.14"
def BRANCH_NAME_MASTER = "master"
def DEFAULT_LOGGING_LEVEL = 'INFO'
def DISTEXT_PROJECT_DIR = "doc/ingenialink-python"
def GITHUB_SSH_CREDENTIALS_ID = 'GithubSSH'

def withGithubCredentials = { Closure body ->
    withCredentials([
        sshUserPrivateKey(
            credentialsId: GITHUB_SSH_CREDENTIALS_ID,
            keyFileVariable: 'GITHUB_SSH_KEY'
        )
    ]) {
        def sshKeyPath = env.GITHUB_SSH_KEY.replace('\\', '/')
        withEnv([
            // Use Jenkins' SSH key for GitHub and avoid prompts during clone.
            "GIT_SSH_COMMAND=ssh -i \"${sshKeyPath}\" -o IdentitiesOnly=yes -o StrictHostKeyChecking=no",
            // Rewrite GitHub HTTPS dependency URLs to SSH so the key is used.
            'GIT_CONFIG_COUNT=1',
            'GIT_CONFIG_KEY_0=url.git@github.com:.insteadOf',
            'GIT_CONFIG_VALUE_0=https://github.com/',
            // Make Poetry use system Git, which honors the settings above.
            'POETRY_SYSTEM_GIT_CLIENT=true',
        ]) {
            body()
        }
    }
}


/* List of markers that require hardware */
def HARDWARE_MARKERS = ["ethernet", "ethercat", "canopen", "multislave", "fsoe", "eoe"]

def reassignFilePermissions() {
    if (isUnix()) {
        sh 'chmod -R 777 .'
    }
}

def cleanWorkspace() {
    isUnix() ? sh('git clean -fdx') : bat('git clean -fdx')
}

VEnvManager venvManager = new VEnvManager(
    pipeline: this,
    default_python_version: DEFAULT_PYTHON_VERSION,
    poetry_default_install_command: "poetry sync --all-groups"
)

PyTestManager testManager = new PyTestManager(pipeline: this, venvManager: venvManager)

/* Define default base test sessions to be used/overridden in stages */
TestSession TEST_SESSIONS = new TestSession(
    covPackageName: "ingenialink",
    covFromSitePackages: false,
    startWiresharkTimeoutS: 10.0,
    importMode: "importlib",
    setAttApiToken: true,
    enableSetupCompatibilityCheck: true,
)
TestSession HW_TEST_SESSIONS = TEST_SESSIONS.override()
TestGroup CAN_TESTS = testManager.createGroup("CAN_TEST_SESSIONS", HW_TEST_SESSIONS.override())
TestGroup ETH_TESTS = testManager.createGroup("ETH_TEST_SESSIONS", HW_TEST_SESSIONS.override()) // Wireshark logging is injected later based on parameter
TestGroup ECAT_TESTS = testManager.createGroup("ECAT_TEST_SESSIONS", HW_TEST_SESSIONS.override()) // Wireshark logging is injected later based on parameter
TestGroup LINUX_DOCKER_TESTS = testManager.createGroup("LINUX_DOCKER_TEST_SESSIONS", TEST_SESSIONS.override())
TestGroup WIN_DOCKER_TESTS = testManager.createGroup("WIN_DOCKER_TEST_SESSIONS", TEST_SESSIONS.override())
TestGroup ARM64_TESTS = testManager.createGroup(
    "ARM64_TEST_SESSIONS",
    TEST_SESSIONS.override(
        covFromSitePackages: true,
        importMode: "append",
    )
)


/*
 * Cron schedules for the develop branch:
 *
 * Nightly builds (every day):
 *   19:00, 23:00 UTC (21:00, 01:00 Barcelona Time)
 *   → Sets RUN_POLICY_NIGHTLY=true so that tests gated on the 'nightly' policy will run.
 *
 * Weekend extra builds (Saturday & Sunday only):
 *   08:00, 14:00 UTC (10:00, 16:00 Barcelona Time)
 *   → Sets RUN_POLICY_NIGHTLY=true and RUN_POLICY_WEEKEND=true so that tests gated on
 *     either 'nightly' or 'weekends' policy will run.
 */
def NIGHTLY_CRON   = '0 19,23 * * * % PYTHON_VERSIONS=All;RUN_POLICY_NIGHTLY=true'
def WEEKEND_CRON   = '0 8,14 * * 6-7 % PYTHON_VERSIONS=All;RUN_POLICY_NIGHTLY=true;RUN_POLICY_WEEKEND=true'
def CRON_SETTINGS  = BRANCH_NAME == "develop" ? "${NIGHTLY_CRON}\n${WEEKEND_CRON}" : ""

def pipelineParams = PyTestParams.pytestParams(this, currentBuild, [
    branchName: env.BRANCH_NAME,
    branchNameMaster: BRANCH_NAME_MASTER,
    runWithParametersConfig: [
        default: 'Set to last build',
    ],
    testSessionFilterConfig: [
        choices: [
            '.*',
            'virtual_drive_tests',
            'no_pcap',
            'pcap',
            'ethercat.*',
            'ethercat_everest.*',
            'ethercat_capitan.*',
            'ethercat_multislave',
            'fsoe.*',
            'fsoe_phase1',
            'fsoe_phase2',
            'canopen.*',
            'canopen_everest.*',
            'canopen_capitan.*',
            'ethernet.*',
            'ethernet_everest.*',
            'ethernet_capitan.*',
        ],
    ],
    pytestLoggingLevelConfig: [
        default: DEFAULT_LOGGING_LEVEL,
    ],
    wiresharkLoggingConfig: [
        default: PyTestParams.BooleanParameterDefault.TRUE_ONLY_ON_DEVELOP_BRANCH,
    ],
    timelineConfig: [
        default: PyTestParams.BooleanParameterDefault.TRUE_ONLY_ON_DEVELOP_BRANCH,
    ],
    profilersConfig: [
        default: PyTestParams.BooleanParameterDefault.TRUE_ONLY_ON_DEVELOP_BRANCH,
    ],
    checkStateScopeConfig: [
        default: 'session',
    ],
])

properties([
    buildDiscarder(
        logRotator(
            daysToKeepStr: env.BRANCH_NAME == 'develop' ? '180' : '90',
            numToKeepStr: env.BRANCH_NAME == 'develop' ? '50' : '10',
            artifactDaysToKeepStr: env.BRANCH_NAME == 'develop' ? '60' : '30',
            artifactNumToKeepStr: env.BRANCH_NAME == 'develop' ? '20' : '5',
        )
    ),
    pipelineTriggers([parameterizedCron(CRON_SETTINGS)]),
    parameters(pipelineParams)
])

pipeline {
    agent none
    options {
        timestamps()
    }
    stages {
        stage('Inspect pipeline parameters') {
            steps {
                echo("${PyTestParams.configSummary(params, env, currentBuild)}")
            }
        }
        stage('Prepare test sessions') {
            agent {
                docker {
                    label 'lin-worker'
                    image LIN_DOCKER_IMAGE
                    args '-u root:root'
                }
            }
            environment {
                VENV_WORKING_FOLDER = "${LIN_DOCKER_TMP_PATH}"
            }
            steps {
                script {
                    cleanUntracked(excludePatterns: ['.venv*'])

                    // Determine which Python versions to run tests against based on branch and parameters
                    Set pythonVersions
                    if (env.BRANCH_NAME == 'master') {
                        pythonVersions = ALL_PYTHON_VERSIONS
                    } else if (env.BRANCH_NAME.startsWith('release/')) {
                        pythonVersions = ALL_PYTHON_VERSIONS
                    } else {
                        def selectedPythonVersions = PyTestParams.readValue(params, 'pythonVersions', env)
                        if (selectedPythonVersions == "MIN_MAX") {
                            pythonVersions = [PYTHON_VERSION_MIN, PYTHON_VERSION_MAX] as Set
                        } else if (selectedPythonVersions == "MIN") {
                            pythonVersions = [PYTHON_VERSION_MIN] as Set
                        } else if (selectedPythonVersions == "MAX") {
                            pythonVersions = [PYTHON_VERSION_MAX] as Set
                        } else if (selectedPythonVersions == "All") {
                            pythonVersions = ALL_PYTHON_VERSIONS
                        } else { // Branch-indexing
                            pythonVersions = [PYTHON_VERSION_MIN] as Set
                        }
                    }

                    // Set dynamic properties according to job and parameters
                    TEST_SESSIONS.setAttributeInCascade(
                        runInVirtualEnvs: venvManager.pythonVersionsToDefaultVenvNames(pythonVersions),
                        jobName: "${env.JOB_NAME}-#${env.BUILD_NUMBER}",
                        checkStateScope: PyTestParams.readValue(params, 'checkStateScope'),
                        archiveData: "*",
                        testSelectionRepeatCount: PyTestParams.readValue(params, 'pytestRepeatCounts'),
                        logLevel: PyTestParams.readValue(params, 'pytestLoggingLevel'),
                        useTimeline: PyTestParams.readValue(params, 'timeline', env, currentBuild),
                        useProfilers: PyTestParams.readValue(params, 'profilers', env, currentBuild)
                    )
                    ARM64_TESTS.baseTestSession.setAttributeInCascade(
                        runInVirtualEnvs: venvManager.pythonVersionsToDefaultVenvNames(
                            [DEFAULT_PYTHON_VERSION] as Set
                        )
                    )

                    // Configure if ECAT and ETH sessions use Wireshark logging based on parameter
                    def wiresharkLogging = PyTestParams.readValue(params, 'wiresharkLogging', env, currentBuild)
                    ECAT_TESTS.baseTestSession.setAttributeInCascade(useWiresharkLogging: wiresharkLogging)
                    ETH_TESTS.baseTestSession.setAttributeInCascade(useWiresharkLogging: wiresharkLogging)

                    testManager.testSessionFilter = PyTestParams.readValue(params, 'testSessionFilter')
                    testManager.testSessionSelection = PyTestParams.readValue(params, 'pytestSelection')

                    // Parse run policy tags from boolean parameters
                    def runPolicyTags = [] as Set
                    if (PyTestParams.readValue(params, 'runPolicyNightly', env, currentBuild)) { runPolicyTags.add("nightly") }
                    if (PyTestParams.readValue(params, 'runPolicyWeekend', env, currentBuild)) { runPolicyTags.add("weekends") }
                    testManager.runPolicyTags = runPolicyTags

                    echo("Test sessions have been configured to run with the following base configuration:\n${TEST_SESSIONS.configSummary()}")

                    // Create a minimal virtual environment for specifier export and test collection
                    venvManager.copyToWorkingFolder()
                    withGithubCredentials {
                        venvManager.createPoetryEnvironment()
                    }

                    // Export specifiers and populate TestGroup sessions (policy + uid-regex evaluated here).
                    testManager.buildTestSessions("tests.setups.rack_specifiers")
                    testManager.buildTestSessions("tests.setups.virtual_drive_specifier")

                    if (env.BRANCH_NAME == 'develop' && BuildParamUtils.isBranchEventBuild(currentBuild)) {
                        HW_TEST_SESSIONS.setAttributeInCascade(
                            shouldRun: false,
                            skipReason: 'Develop webhook/indexing builds do not run hardware tests',
                        )
                    }

                    // Pcap tests run on the EtherCAT machine since they are not in rack_specifiers.
                    ECAT_TESTS.addSession(uid: "pcap", markers: "pcap", stageName: "Pcap Tests")

                    // Linux pcap tests: runs pcap-marked tests that do not need hardware.
                    LINUX_DOCKER_TESTS.addSession(
                        uid: "pcap",
                        markers: "pcap",
                        stageName: "Pcap Tests (Linux)")

                    // Linux unit tests: everything that does not have a marker.
                    LINUX_DOCKER_TESTS.addSession(
                        uid: "no_pcap",
                        markers: PyTestManager.markersExcludeString(HARDWARE_MARKERS + ["virtual", "pcap", "no_pcap"]),
                        stageName: "Unit Tests (Linux)")

                    // Windows unit tests: mirrors the ad-hoc session in Build Windows for dashboard visibility.
                    WIN_DOCKER_TESTS.addSession(
                        uid: "no_pcap",
                        markers: PyTestManager.markersExcludeString(["virtual", "pcap"] + HARDWARE_MARKERS),
                        stageName: "Unit Tests (Windows)")

                    ARM64_TESTS.addSession(
                        uid: "no_pcap",
                        markers: PyTestManager.markersExcludeString(HARDWARE_MARKERS + ["virtual", "pcap", "no_pcap"]),
                        stageName: "Unit Tests (ARM64)")

                    testManager.echoTestGroupsSummary()
                    testManager.collectTestsForDashboard()
                    testManager.resolveSessions()
                    testManager.calculateSelectionCoverage()
                    testManager.generateTestDashboard()
                }
            }
            post {
                always {
                    reassignFilePermissions()
                }
            }
        }

        stage('Build and Tests') {
            parallel {
                stage('Build Windows') {
                    agent {
                        docker {
                            label SW_NODE
                            image WIN_DOCKER_IMAGE
                        }
                    }
                    environment {
                        VENV_WORKING_FOLDER = "${WIN_DOCKER_TMP_PATH}"
                    }
                    stages {
                        stage('Move workspace') {
                            steps {
                                script {
                                    venvManager.copyToWorkingFolder()
                                }
                            }
                        }
                        stage('Create virtual environments') {
                            steps {
                                script {
                                    withGithubCredentials {
                                        venvManager.createPoetryEnvironments(
                                            pythonVersions: venvManager.defaultVenvNamesToVersion(WIN_DOCKER_TESTS.baseTestSession.runInVirtualEnvs) + [DEFAULT_PYTHON_VERSION] as Set
                                        )
                                    }
                                }
                            }
                        }
                        stage('Run Docker tests (Windows)') {
                            when {
                                expression {
                                    WIN_DOCKER_TESTS.anyShouldRun()
                                }
                            }
                            steps {
                                script {
                                    WIN_DOCKER_TESTS.runTestStages()
                                }
                            }
                        }
                    }
                }
                stage('Linux Docker Tests and Documentation') {
                    agent {
                        docker {
                            label 'lin-worker'
                            image LIN_DOCKER_IMAGE
                            args '-u root:root'
                        }
                    }
                    environment {
                        VENV_WORKING_FOLDER = "${LIN_DOCKER_TMP_PATH}"
                    }
                    stages {
                        stage('Check Dependencies') {
                            steps {
                                script {
                                    def excludeManagers = ['poetry:tests', 'git_submodules']
                                    if (env.BRANCH_NAME != 'master' && !env.BRANCH_NAME.startsWith('release/')) {
                                        excludeManagers.add('jenkins_shared_library')
                                    }
                                    checkDependencies(excludeManagers: excludeManagers)
                                }
                            }
                        }
                        stage('Move workspace') {
                            steps {
                                script {
                                    cleanWorkspace()
                                    venvManager.copyToWorkingFolder()
                                }
                            }
                        }
                        stage('Create virtual environments') {
                            steps {
                                script {
                                    withGithubCredentials {
                                        venvManager.createPoetryEnvironments(
                                            pythonVersions: venvManager.defaultVenvNamesToVersion(LINUX_DOCKER_TESTS.baseTestSession.runInVirtualEnvs) + [DEFAULT_PYTHON_VERSION] as Set
                                        )
                                    }
                                }
                            }
                        }
                        stage('Build wheels') {
                            steps {
                                script {
                                    venvManager.runInWorkingFolder("rm -rf dist")
                                    venvManager.withPython(DEFAULT_PYTHON_VERSION) { venv ->
                                        venv.run("poetry run poe build")
                                    }
                                    venvManager.copyFromWorkingFolder("dist/")
                                }
                                archiveArtifacts artifacts: "dist/*"
                            }
                        }
                        stage('Make a static type analysis') {
                            steps {
                                script {
                                    venvManager.withPython(DEFAULT_PYTHON_VERSION) { venv ->
                                        venv.run("poetry run poe type")
                                    }
                                }
                            }
                        }
                        stage('Check formatting') {
                            steps {
                                script {
                                    venvManager.withPython(DEFAULT_PYTHON_VERSION) { venv ->
                                        venv.run("poetry run poe format")
                                    }
                                }
                            }
                        }
                        stage('Run Linux Docker tests') {
                            when {
                                expression { LINUX_DOCKER_TESTS.anyShouldRun() }
                            }
                            steps {
                                script {
                                    LINUX_DOCKER_TESTS.runTestStages()
                                }
                            }
                        }
                        stage('Generate documentation') {
                            steps {
                                script {
                                    venvManager.withPython(DEFAULT_PYTHON_VERSION) { venv ->
                                        venv.run("poetry run poe docs")
                                    }
                                    venvManager.copyFromWorkingFolder("_docs/")
                                    archiveArtifacts artifacts: '_docs/**'
                                }
                            }
                        }
                        stage('Publish Novanta PyPi') {
                            steps {
                                publishNovantaPyPi('dist/*')
                            }
                        }
                        stage('Publish PyPi') {
                            when {
                                branch 'master'
                            }
                            steps {
                                publishPyPi('dist/*')
                            }
                        }
                        stage('Publish documentation') {
                            when {
                                branch BRANCH_NAME_MASTER
                            }
                            steps {
                                publishDistExt('_docs', DISTEXT_PROJECT_DIR, true)
                            }
                        }
                    }
                    post {
                        always {
                            reassignFilePermissions()
                        }
                    }
                }
                stage('ARM64 manylinux wheel') {
                    agent none
                    stages {
                        stage('Build and test ARM64 wheel') {
                            agent {
                                docker {
                                    label ARM64_NODE
                                    image ARM64_MANYLINUX_IMAGE
                                    args '-u root:root'
                                }
                            }
                            environment {
                                VENV_WORKING_FOLDER = "${ARM64_DOCKER_TMP_PATH}"
                            }
                            stages {
                                stage('Move workspace') {
                                    steps {
                                        script {
                                            cleanWorkspace()
                                            venvManager.copyToWorkingFolder()
                                        }
                                    }
                                }
                                stage('Install Poetry') {
                                    steps {
                                        sh "${ARM64_PYTHON_EXECUTABLE} -m pip install poetry==2.5.1"
                                        sh "ln -sf ${ARM64_PYTHON_BIN}/poetry /usr/local/bin/poetry"
                                    }
                                }
                                stage('Create virtual environments') {
                                    steps {
                                        script {
                                            withGithubCredentials {
                                                venvManager.createPoetryEnvironments(
                                                    pythonVersions: venvManager.defaultVenvNamesToVersion(
                                                        ARM64_TESTS.baseTestSession.runInVirtualEnvs
                                                    ),
                                                    pythonExecutable: ARM64_PYTHON_EXECUTABLE
                                                )
                                            }
                                        }
                                    }
                                }
                                stage('Build ARM64 wheel') {
                                    steps {
                                        script {
                                            venvManager.withPython(DEFAULT_PYTHON_VERSION) { venv ->
                                                venv.run('poetry run poe build')
                                                venv.run('poetry run poe repair-wheel')
                                                venv.run('rm dist/*linux_aarch64.whl')
                                            }

                                            venvManager.copyFromWorkingFolder('dist/')
                                        }
                                        archiveArtifacts(
                                            artifacts: 'dist/*manylinux_2_28_aarch64.whl',
                                            fingerprint: true
                                        )
                                    }
                                }

                                stage('Install ARM64 wheel') {
                                    steps {
                                        script {
                                            venvManager.withPython(DEFAULT_PYTHON_VERSION) { venv ->
                                                // Venvs are created with --without-pip, so bootstrap pip first
                                                venv.run('python -m ensurepip')
                                                venv.run(
                                                    'python -m pip install ingenialink --force-reinstall --no-deps ' +
                                                    '--no-index --find-links dist'
                                                )
                                            }
                                        }
                                    }
                                }
                                stage('Run ARM64 unit tests') {
                                    when {
                                        expression {
                                            ARM64_TESTS.anyShouldRun()
                                        }
                                    }
                                    steps {
                                        script {
                                            ARM64_TESTS.runTestStages()
                                        }
                                    }
                                }
                                stage('Stash ARM64 wheel') {
                                    when {
                                        expression {
                                            ARM64_TESTS.anyShouldRun()
                                        }
                                    }
                                    steps {
                                        stash(
                                            name: 'publish-files-arm64',
                                            includes: 'dist/*manylinux_2_28_aarch64.whl'
                                        )
                                    }
                                }
                            }
                            post {
                                always {
                                    reassignFilePermissions()
                                }
                            }
                        }
                        stage('Publish ARM64 wheel') {
                            when {
                                beforeAgent true
                                expression {
                                    ARM64_TESTS.anyShouldRun()
                                }
                            }
                            agent {
                                docker {
                                    label 'lin-worker'
                                    image LIN_DOCKER_IMAGE
                                    args '-u root:root'
                                }
                            }
                            steps {
                                script {
                                    cleanWorkspace()
                                }

                                unstash 'publish-files-arm64'

                                publishNovantaPyPi(
                                    'dist/*manylinux_2_28_aarch64.whl'
                                )
                            }
                        }
                    }
                }
                stage('EtherCAT/No Connection - Tests') {
                    when {
                        beforeOptions true
                        beforeAgent true
                        expression {
                            ECAT_TESTS.anyShouldRun()
                        }
                    }
                    options {
                        lock(ECAT_NODE_LOCK)
                    }
                    agent {
                        label ECAT_NODE
                    }
                    stages {
                        stage('Create virtual environments') {
                            steps {
                                script {
                                    withGithubCredentials {
                                        venvManager.createPoetryEnvironments(
                                            pythonVersions: venvManager.defaultVenvNamesToVersion(ECAT_TESTS.baseTestSession.runInVirtualEnvs)
                                        )
                                    }
                                }
                            }
                        }
                        stage('Run EtherCAT Tests') {
                            steps {
                                script {
                                    ECAT_TESTS.runTestStages()
                                }
                            }
                        }
                    }
                }
                stage('CANopen/Ethernet - Tests') {
                    when {
                        beforeOptions true
                        beforeAgent true
                        expression {
                            CAN_TESTS.anyShouldRun() || ETH_TESTS.anyShouldRun()
                        }
                    }
                    options {
                        lock(CAN_NODE_LOCK)
                    }
                    agent {
                        label CAN_NODE
                    }
                    stages {
                        stage('Create virtual environments') {
                            steps {
                                script {
                                    withGithubCredentials {
                                        venvManager.createPoetryEnvironments(
                                            pythonVersions: venvManager.defaultVenvNamesToVersion(HW_TEST_SESSIONS.runInVirtualEnvs)
                                        )
                                    }
                                }
                            }
                        }
                        stage('Run CANopen/Ethernet Tests') {
                            steps {
                                script {
                                    CAN_TESTS.runTestStages()
                                    ETH_TESTS.runTestStages()
                                }
                            }
                        }
                    }
                }
            }
        }
        stage('Publish coverage') {
            agent {
                docker {
                    label SW_NODE
                    image WIN_DOCKER_IMAGE
                }
            }
            environment {
                VENV_WORKING_FOLDER = "C:\\Users\\ContainerAdministrator\\ingenialink_python"
            }
            steps {
                script {
                    def coverage_files = testManager.getCoverageFiles()
                    venvManager.copyToWorkingFolder()
                    withGithubCredentials {
                        venvManager.createPoetryEnvironment()
                    }

                    if (coverage_files) {
                        venvManager.withPython(DEFAULT_PYTHON_VERSION) { venv ->
                            venv.run("poetry run poe cov-combine -- ${coverage_files.join(' ')}")
                            venv.run("poetry run poe cov-report")
                        }
                        venvManager.copyFromWorkingFolder("coverage.xml")
                        recordCoverage(tools: [[parser: 'COBERTURA', pattern: 'coverage.xml']])
                        archiveArtifacts artifacts: '*.xml'
                    }

                    testManager.generateTestDashboard()
                }
            }
        }
    }
}
