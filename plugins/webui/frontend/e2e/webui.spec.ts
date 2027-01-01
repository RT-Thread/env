import { expect, test } from '@playwright/test'
import { spawn } from 'node:child_process'
import { cp, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { resolve } from 'node:path'

let serverProcess
let launchUrl
let temporaryRoot
let authenticatedState
let buildInsightPackage
let buildInsightUpgradePackage
let probePackage
let keepAlivePackage
let lifecycleContext

test.describe.configure({ mode: 'serial' })

async function openInstalledPlugin(page, name) {
  const card = page.locator('.installed-card').filter({ hasText: name })
  await card.getByRole('button', { name: '打开' }).click()
  const dialog = page.getByRole('dialog', { name: `打开 ${name}` })
  await expect(dialog).toBeVisible()
  await dialog.getByRole('button', { name: '打开' }).click()
  await expect(dialog).toHaveCount(0)
}

async function setPluginSidebar(page, name, enabled) {
  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await page.getByRole('tab', { name: '已安装' }).click()
  const card = page.locator('.installed-card').filter({ hasText: name })
  await card.getByRole('button', { name: '管理' }).click()
  const dialog = page.getByRole('dialog', { name: '插件管理' })
  await expect(dialog).toBeVisible()
  const toggle = dialog.locator('.manage-sidebar-setting .el-switch')
  const toggleInput = dialog.getByRole('switch', { name: `在侧边栏显示 ${name}` })
  if ((await toggleInput.getAttribute('aria-checked')) !== String(enabled)) {
    await toggle.click()
    await expect(toggleInput).toHaveAttribute('aria-checked', String(enabled))
  }
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
}

async function run(command, args, options) {
  const child = spawn(command, args, { ...options, stdio: ['ignore', 'pipe', 'pipe'] })
  let output = ''
  child.stdout.on('data', (chunk) => { output += chunk.toString() })
  child.stderr.on('data', (chunk) => { output += chunk.toString() })
  const code = await new Promise((resolveExit) => child.once('exit', resolveExit))
  if (code !== 0) throw new Error(`${command} exited with ${code}: ${output}`)
  return output
}

test.beforeAll(async () => {
  temporaryRoot = await mkdtemp(resolve(tmpdir(), 'env-webui-e2e-'))
  const repository = resolve(process.cwd(), '../../..')
  const envScript = resolve(repository, 'env.py')
  const examples = resolve(repository, 'plugins', 'examples')
  const packages = resolve(temporaryRoot, 'packages')

  buildInsightPackage = resolve(
    examples,
    'prebuilt',
    'org.rt-thread.build-insight-1.0.0-py3-none-any.epack',
  )
  const upgradeProject = resolve(temporaryRoot, 'build-insight-1.1.0')
  await cp(resolve(examples, 'build-insight-1.0.0'), upgradeProject, { recursive: true })
  const manifestPath = resolve(upgradeProject, 'manifest.json')
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'))
  manifest.version = '1.1.0'
  await writeFile(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`)
  await run('python', ['-m', 'plugins.epack.cli', 'build', upgradeProject, '-o', packages], { cwd: repository })
  buildInsightUpgradePackage = resolve(
    packages,
    'org.rt-thread.build-insight-1.1.0-py3-none-any.epack',
  )
  await run(
    'python',
    ['-m', 'plugins.epack.cli', 'build', resolve(examples, 'probe-flash-0.9.6'), '-o', packages],
    { cwd: repository },
  )
  probePackage = resolve(packages, 'org.rt-thread.probe-flash-0.9.6-py3-none-any.epack')

  const keepAliveProject = resolve(temporaryRoot, 'quality-gate-keep-alive')
  await cp(resolve(examples, 'quality-gate-1.0.0'), keepAliveProject, { recursive: true })
  const keepAliveManifestPath = resolve(keepAliveProject, 'manifest.json')
  const keepAliveManifest = JSON.parse(await readFile(keepAliveManifestPath, 'utf8'))
  keepAliveManifest.compatibility.platforms = ['any']
  keepAliveManifest.compatibility.architectures = ['any']
  keepAliveManifest.webui.keep_alive = true
  await writeFile(keepAliveManifestPath, `${JSON.stringify(keepAliveManifest, null, 2)}\n`)
  await writeFile(resolve(keepAliveProject, 'frontend', 'index.html'), `<!doctype html>
<html lang="zh-CN"><head><meta charset="UTF-8"><title>Quality Gate</title></head>
<body><main><h1>Quality Gate</h1><label for="state-input">页面状态</label><input id="state-input" aria-label="页面状态"></main></body></html>
`)
  await run('python', ['-m', 'plugins.epack.cli', 'build', keepAliveProject, '-o', packages], { cwd: repository })
  keepAlivePackage = resolve(packages, 'org.env-community.quality-gate-1.0.0-py3-none-any.epack')

  serverProcess = spawn('python', [
    envScript,
    'webui',
    '--no-browser',
    '--env-root', resolve(temporaryRoot, 'env'),
  ], {
    cwd: temporaryRoot,
    env: {
      ...process.env,
      ENV_PLUGIN_LAUNCHER_DIR: resolve(temporaryRoot, 'launchers'),
      PYTHONUNBUFFERED: '1',
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  launchUrl = await new Promise((resolveUrl, reject) => {
    let output = ''
    const timer = setTimeout(() => reject(new Error(`env webui did not start: ${output}`)), 10_000)
    serverProcess.stdout.on('data', (chunk) => {
      output += chunk.toString()
      const match = output.match(/Launch URL: (http:\/\/[^\s]+)/)
      if (match) {
        clearTimeout(timer)
        resolveUrl(match[1])
      }
    })
    serverProcess.stderr.on('data', (chunk) => { output += chunk.toString() })
    serverProcess.on('exit', (code) => {
      clearTimeout(timer)
      reject(new Error(`env webui exited with ${code}: ${output}`))
    })
  })
})

test.afterAll(async () => {
  if (serverProcess && serverProcess.exitCode === null) {
    serverProcess.kill('SIGINT')
    await new Promise((resolveExit) => serverProcess.once('exit', resolveExit))
  }
  if (lifecycleContext) await lifecycleContext.close()
  if (temporaryRoot) await rm(temporaryRoot, { recursive: true, force: true })
})

test('desktop installs and opens a local WebUI package', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } })
  const page = await context.newPage()
  const consoleErrors = []
  page.on('console', (message) => {
    if (message.type() === 'error') consoleErrors.push(message.text())
  })
  await page.goto(launchUrl)
  await expect(page.getByRole('heading', { name: '项目首页', exact: true })).toBeVisible()
  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await expect(page.getByRole('heading', { name: '插件中心' })).toBeVisible()
  await expect(page.locator('.topbar')).toHaveCount(0)
  await expect(page.locator('.sidebar-footer').getByRole('button', { name: '退出 WebUI' })).toBeVisible()
  const sidebarToggle = page.getByRole('button', { name: '折叠侧边栏' })
  await expect(sidebarToggle).toBeVisible()
  await sidebarToggle.click()
  await expect(page.locator('.app-shell')).toHaveClass(/sidebar-collapsed/)
  await expect(page.getByRole('button', { name: '展开侧边栏' })).toBeVisible()
  await page.getByRole('button', { name: '展开侧边栏' }).click()
  await expect(page.locator('.app-shell')).not.toHaveClass(/sidebar-collapsed/)
  await expect(page.locator('.brand-logo')).toBeVisible()
  await expect(page.locator('.brand-logo')).toHaveAttribute('alt', 'RT-Thread Env')
  await expect(page.locator('.brand').getByText('RT-Thread Env', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('tab', { name: '本地安装' })).toBeVisible()
  await expect(page.getByRole('tab', { name: '在线插件' })).toHaveCount(0)
  await expect(page.getByRole('tab', { name: '发现插件' })).toHaveCount(0)
  expect(await page.locator('.plugin-tabs .el-tabs__item').allTextContents()).toEqual(['已安装', '本地安装'])
  await expect(page.getByText('工作台', { exact: true })).toHaveCount(0)
  await expect(page.getByText('终端', { exact: true })).toHaveCount(0)
  await expect(page.getByText('任务', { exact: true })).toHaveCount(0)

  await page.getByRole('tab', { name: '本地安装' }).click()
  await page.locator('.local-upload-zone input[type="file"]').setInputFiles(buildInsightPackage)
  await expect(page.locator('.package-review').getByRole('heading', { name: 'Build Insight' })).toBeVisible()
  await page.locator('.package-review').getByText('我已确认来源并接受未签名包风险', { exact: true }).click()
  await page.getByRole('button', { name: '安装本地包' }).click()

  const buildCard = page.locator('.installed-card').filter({ hasText: 'Build Insight' })
  await expect(buildCard).toBeVisible()
  await buildCard.getByRole('button', { name: '详情' }).click()
  await expect(page.getByRole('dialog').getByRole('heading', { name: 'Build Insight' })).toBeVisible()
  await page.getByRole('dialog').getByRole('button', { name: '关闭', exact: true }).click()
  await openInstalledPlugin(page, 'Build Insight')

  const pluginFrame = page.locator('iframe[title="Build Insight"]')
  await expect(pluginFrame).toBeVisible()
  await expect(page).toHaveURL(/plugin=org\.rt-thread\.build-insight/)
  await expect(pluginFrame.contentFrame().getByRole('heading', { name: '固件构建分析' })).toBeVisible()
  await expect(pluginFrame.contentFrame().getByText('SDK 1.0.0')).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  expect(consoleErrors).toEqual([])
  authenticatedState = await context.storageState()
  await context.close()
})

test('plugin center prioritizes installed plugins when the market is enabled', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.route('**/api/v1/session', async (route) => {
    const response = await route.fetch()
    const body = await response.json()
    body.data.market = { enabled: true, url: 'http://market.test', source: 'env' }
    await route.fulfill({ response, json: body })
  })
  await page.goto(new URL('/', launchUrl).toString())
  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await expect(page.getByRole('heading', { name: '插件中心' })).toBeVisible()
  expect(await page.locator('.plugin-tabs .el-tabs__item').allTextContents()).toEqual(['已安装', '在线插件', '本地安装'])
  await expect(page.getByRole('tab', { name: '已安装' })).toHaveAttribute('aria-selected', 'true')
  await context.close()
})

for (const viewport of [{ width: 1440, height: 900 }, { width: 1024, height: 768 }, { width: 1920, height: 1080 }, { width: 390, height: 844 }]) {
  test(`home leads navigation and documentation stays built-in at ${viewport.width}px`, async ({ browser }, testInfo) => {
    const context = await browser.newContext({
      viewport,
      ...(authenticatedState ? { storageState: authenticatedState } : {}),
    })
    const page = await context.newPage()
    const forumRequests = []
    page.on('request', (request) => {
      if (new URL(request.url()).hostname === 'club.rt-thread.org') forumRequests.push(request.url())
    })
    await context.route('https://www.rt-thread.org/document/site/**', async (route) => {
      await route.fulfill({
        contentType: 'text/html; charset=utf-8',
        body: '<!doctype html><html><body><h1>文档测试页</h1><input aria-label="文档搜索"></body></html>',
      })
    })
    await page.goto(authenticatedState ? new URL('/', launchUrl).toString() : launchUrl)
    await expect(page.getByRole('heading', { name: '项目首页', exact: true })).toBeVisible()
    const entries = page.locator('.plugin-navigation > .nav-entry')
    await expect(entries.nth(0)).toContainText('项目首页')
    await expect(entries.nth(1)).toContainText('文档中心')
    await expect(entries.nth(0).locator('svg')).toHaveCount(1)
    await expect(entries.nth(1).locator('svg')).toHaveCount(1)
    await expect(page.getByRole('button', { name: 'RT-Thread 论坛', exact: true })).toHaveCount(0)

    async function navigate(name) {
      if (viewport.width < 840) await page.getByRole('button', { name: '打开导航' }).click()
      await page.getByRole('button', { name, exact: true }).click()
    }

    const savedNavigationPreference = await page.evaluate(() => localStorage.getItem('env-sidebar-collapsed'))
    const navigationWasCollapsed = await page.locator('.app-shell').evaluate((element) => element.classList.contains('sidebar-collapsed'))
    await navigate('文档中心')
    await expect(page).toHaveURL(/view=documentation/)
    await expect(page.locator('.community-toolbar')).toHaveCount(0)
    const frame = page.locator('.community-frame[title="文档中心"]')
    await expect(frame.contentFrame().getByRole('heading', { name: '文档测试页' })).toBeVisible()
    async function assertDocumentationBounds(sidebarWidth) {
      const mainBounds = await page.locator('.main-shell').boundingBox()
      const panelBounds = await page.locator('.community-view').boundingBox()
      const frameBounds = await frame.boundingBox()
      expect(mainBounds.width).toBeCloseTo(viewport.width - sidebarWidth, 0)
      expect(panelBounds.width).toBeCloseTo(mainBounds.width, 0)
      expect(panelBounds.height).toBeCloseTo(mainBounds.height, 0)
      expect(frameBounds.width).toBeCloseTo(mainBounds.width, 0)
      expect(frameBounds.height).toBeCloseTo(mainBounds.height, 0)
      expect(frameBounds.x).toBeCloseTo(mainBounds.x, 0)
      expect(frameBounds.y).toBeCloseTo(mainBounds.y, 0)
      await expect(page.locator('.plugin-content')).toBeHidden()
    }
    if (navigationWasCollapsed) await expect(page.locator('.app-shell')).toHaveClass(/sidebar-collapsed/)
    else await expect(page.locator('.app-shell')).not.toHaveClass(/sidebar-collapsed/)
    if (viewport.width >= 840) {
      const initialSidebarWidth = navigationWasCollapsed ? 72 : 244
      const toggledSidebarWidth = navigationWasCollapsed ? 244 : 72
      await expect.poll(async () => (await frame.boundingBox()).width).toBeCloseTo(viewport.width - initialSidebarWidth, 0)
      await assertDocumentationBounds(initialSidebarWidth)
      await page.getByRole('button', { name: navigationWasCollapsed ? '展开侧边栏' : '折叠侧边栏' }).click()
      await expect.poll(async () => (await frame.boundingBox()).width).toBeCloseTo(viewport.width - toggledSidebarWidth, 0)
      await assertDocumentationBounds(toggledSidebarWidth)
      await page.getByRole('button', { name: navigationWasCollapsed ? '折叠侧边栏' : '展开侧边栏' }).click()
      await expect.poll(async () => (await frame.boundingBox()).width).toBeCloseTo(viewport.width - initialSidebarWidth, 0)
      await assertDocumentationBounds(initialSidebarWidth)
    } else {
      await assertDocumentationBounds(0)
    }
    expect(await page.evaluate(() => localStorage.getItem('env-sidebar-collapsed'))).toBe(savedNavigationPreference)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await page.screenshot({ path: testInfo.outputPath('documentation.png') })

    await frame.contentFrame().getByRole('textbox', { name: '文档搜索' }).fill('rt-thread')
    await navigate('项目首页')
    await expect(page.getByRole('heading', { name: '项目首页', exact: true })).toBeVisible()
    if (navigationWasCollapsed) await expect(page.locator('.app-shell')).toHaveClass(/sidebar-collapsed/)
    else await expect(page.locator('.app-shell')).not.toHaveClass(/sidebar-collapsed/)
    await navigate('文档中心')
    await expect(frame.contentFrame().getByRole('textbox', { name: '文档搜索' })).toHaveValue('rt-thread')

    await page.goto(new URL('/?view=documentation', launchUrl).toString())
    await expect(frame.contentFrame().getByRole('heading', { name: '文档测试页' })).toBeVisible()
    await page.goto(new URL('/?view=forum', launchUrl).toString())
    await expect(page.getByRole('heading', { name: '项目首页', exact: true })).toBeVisible()
    await expect(page).not.toHaveURL(/view=forum/)
    await expect(page.locator('.community-frame')).toHaveCount(0)
    expect(forumRequests).toEqual([])
    await context.close()
  })
}

test('permissions, local upgrade and CLI package import stay synchronized', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())
  await setPluginSidebar(page, 'Build Insight', true)
  let buildCard = page.locator('.installed-card').filter({ hasText: 'Build Insight' })
  await buildCard.getByRole('button', { name: '管理' }).click()
  await page.getByText('读取工作区', { exact: true }).click()
  await page.getByRole('button', { name: '保存权限' }).click()
  await page.keyboard.press('Escape')

  await page.locator('.nav-entry').filter({ hasText: 'Build Insight' }).click()
  await expect(page.getByRole('heading', { name: '需要恢复权限' })).toBeVisible()
  await page.getByRole('button', { name: '管理权限' }).click()
  await page.getByText('读取工作区', { exact: true }).click()
  await page.getByRole('button', { name: '保存权限' }).click()
  await page.getByRole('button', { name: '运行诊断' }).click()
  await expect(page.getByText('诊断通过')).toBeVisible()
  await page.getByRole('button', { name: '从本地包更新' }).click()

  const upgradeDialog = page.getByRole('dialog', { name: '从本地包更新' })
  await upgradeDialog.locator('.upload-zone input[type="file"]').setInputFiles(buildInsightUpgradePackage)
  await expect(upgradeDialog.getByText('Build Insight · v1.1.0')).toBeVisible()
  await upgradeDialog.getByText('我已确认来源并接受未签名包风险', { exact: true }).click()
  await upgradeDialog.getByRole('button', { name: '确认更新' }).click()

  await page.locator('.sidebar-footer').getByText('插件中心', { exact: true }).click()
  await page.getByRole('tab', { name: '已安装' }).click()
  buildCard = page.locator('.installed-card').filter({ hasText: 'Build Insight' })
  await expect(buildCard.getByText('v1.1.0')).toBeVisible()
  await page.getByRole('tab', { name: '本地安装' }).click()
  await page.locator('.local-upload-zone input[type="file"]').setInputFiles(probePackage)
  await expect(page.locator('.package-review').getByRole('heading', { name: 'Probe & Flash' })).toBeVisible()
  await page.locator('.package-review').getByText('我已确认来源并接受未签名包风险', { exact: true }).click()
  await page.getByRole('button', { name: '安装本地包' }).click()
  await expect(page.locator('.installed-card').filter({ hasText: 'Probe & Flash' })).toBeVisible()
  await expect(page.locator('.plugin-navigation').getByText('Probe & Flash', { exact: true })).toHaveCount(0)
  authenticatedState = await context.storageState()
  await context.close()
})

test('mobile navigation keeps local plugin management above settings', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())
  await page.getByRole('button', { name: '打开导航' }).click()
  const footer = page.locator('.sidebar-footer')
  const order = await footer.locator('.nav-entry').allTextContents()
  expect(order[0]).toContain('插件中心')
  expect(order[1]).toContain('设置')
  expect(order[2]).toContain('退出 WebUI')
  await footer.getByText('插件中心', { exact: true }).click()
  await expect(page.getByRole('tab', { name: '本地安装' })).toBeVisible()
  await page.getByRole('tab', { name: '已安装' }).click()
  await expect(page.locator('.plugin-grid .plugin-card:visible')).toHaveCount(2)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  await context.close()
})

for (const palette of [
  { theme: 'light', background: 'rgb(233, 238, 236)', foreground: 'rgb(15, 118, 110)' },
  { theme: 'dark', background: 'rgb(48, 56, 51)', foreground: 'rgb(56, 170, 160)' },
]) {
  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    test(`plugin icon palette matches ${palette.theme} theme at ${viewport.width}px`, async ({ browser }, testInfo) => {
      const context = await browser.newContext({ viewport, storageState: authenticatedState })
      await context.addInitScript((theme) => localStorage.setItem('env-theme', theme), palette.theme)
      const page = await context.newPage()
      await page.goto(new URL('/', launchUrl).toString())
      if (viewport.width < 840) await page.getByRole('button', { name: '打开导航' }).click()
      await page.getByRole('button', { name: '插件中心', exact: true }).click()
      const icons = page.locator('.installed-card .plugin-icon')
      await expect(icons).toHaveCount(2)
      for (const icon of await icons.all()) {
        await expect(icon).toHaveCSS('background-color', palette.background)
        await expect(icon.locator('svg')).toHaveCSS('color', palette.foreground)
      }
      expect(await page.locator('.plugin-center-view').evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true)
      await page.screenshot({ path: testInfo.outputPath(`plugin-icons-${palette.theme}-${viewport.width}.png`), animations: 'disabled' })
      await page.locator('.installed-card').first().getByRole('button', { name: '详情' }).click()
      await expect(page.getByRole('dialog').locator('.plugin-icon')).toHaveCSS('background-color', palette.background)
      await context.close()
    })
  }
}

test('SDK settings previews and applies a toolchain change', async ({ browser }) => {
  const contextOptions: Parameters<typeof browser.newContext>[0] = { viewport: { width: 1440, height: 900 } }
  if (authenticatedState) contextOptions.storageState = authenticatedState
  const context = await browser.newContext(contextOptions)
  const page = await context.newPage()
  const disabledSnapshot = {
    available: true,
    platform: 'Linux',
    packages_root: '/tmp/env/packages',
    index_root: '/tmp/env/packages/sdk/Linux',
    config_path: '/tmp/env/tools/scripts/.config',
    revision: 'r1',
    config_revision: 'r1',
    packages: [{
      name: 'demo-gcc',
      description: '演示工具链',
      enabled: false,
      expected_version: null,
      installed_version: null,
      state: 'disabled',
      versions: [{ version: 'v1', url: 'https://example.invalid/demo-v1.tar.gz', filename: 'demo-v1.tar.gz' }],
    }],
  }
  const installedSnapshot = {
    ...disabledSnapshot,
    packages: [{
      ...disabledSnapshot.packages[0],
      enabled: true,
      expected_version: 'v1',
      installed_version: 'v1',
      state: 'installed',
    }],
  }
  let taskSnapshot = installedSnapshot
  let taskPlanId = 'install-plan'
  let taskPollCount = 0
  let taskCancelled = false
  await page.route('**/api/v1/sdk', async (route) => {
    await route.fulfill({ json: { data: disabledSnapshot } })
  })
  await page.route('**/api/v1/sdk/plan', async (route) => {
    const selection = route.request().postDataJSON().packages[0]
    const removing = !selection.enabled
    await route.fulfill({
      json: {
        data: {
          plan_id: removing ? 'remove-plan' : 'install-plan',
          revision: 'r1',
          config_revision: 'r1',
          operations: removing
            ? [{ action: 'remove', name: 'demo-gcc', version: 'v1' }]
            : [{ action: 'install', name: 'demo-gcc', from_version: null, to_version: 'v1' }],
          remove_confirmation: removing ? ['demo-gcc'] : [],
          snapshot: removing ? installedSnapshot : disabledSnapshot,
        },
      },
    })
  })
  await page.route('**/api/v1/sdk/apply', async (route) => {
    const request = route.request().postDataJSON()
    taskPlanId = request.plan_id
    taskPollCount = 0
    taskCancelled = false
    taskSnapshot = taskPlanId === 'remove-plan' ? disabledSnapshot : installedSnapshot
    if (taskPlanId === 'remove-plan') expect(request.confirm_remove).toEqual(['demo-gcc'])
    await route.fulfill({
      status: 202,
      json: { data: { task_id: 'task-e2e', plan_id: taskPlanId, status: 'queued', stage: 'queued', progress: 0, error: null } },
    })
  })
  await page.route('**/api/v1/sdk/tasks/**', async (route) => {
    if (route.request().method() === 'POST' && route.request().url().endsWith('/cancel')) {
      taskCancelled = true
      await route.fulfill({
        status: 202,
        json: {
          data: {
            task_id: 'task-e2e',
            plan_id: taskPlanId,
            status: 'cancelled',
            stage: 'cancelled',
            progress: 12,
            message: '更新已取消，临时变更已回滚',
            downloaded_bytes: 1048576,
            total_bytes: 8388608,
            download_speed: 524288,
            operation_index: 1,
            operation_total: 1,
            operations: [{ action: 'install', name: 'demo-gcc', to_version: 'v1', status: 'cancelled', stage: 'cancelled', progress: 12, message: '更新已取消，临时变更已回滚', downloaded_bytes: 1048576, total_bytes: 8388608, download_speed: 524288 }],
            error: null,
          },
        },
      })
      return
    }
    taskPollCount += 1
    if (taskCancelled) {
      await route.fulfill({
        json: {
          data: {
            task_id: 'task-e2e',
            plan_id: taskPlanId,
            status: 'cancelled',
            stage: 'cancelled',
            progress: 12,
            message: '更新已取消，临时变更已回滚',
            downloaded_bytes: 1048576,
            total_bytes: 8388608,
            download_speed: 524288,
            operation_index: 1,
            operation_total: 1,
            operations: [{ action: 'install', name: 'demo-gcc', to_version: 'v1', status: 'cancelled', stage: 'cancelled', progress: 12, message: '更新已取消，临时变更已回滚', downloaded_bytes: 1048576, total_bytes: 8388608, download_speed: 524288 }],
            error: null,
          },
        },
      })
      return
    }
    if (taskPollCount <= 3) {
      if (taskPollCount === 1) await new Promise((resolve) => setTimeout(resolve, 420))
      const installing = taskPlanId !== 'remove-plan'
      await route.fulfill({
        json: {
          data: {
            task_id: 'task-e2e',
            plan_id: taskPlanId,
            status: 'running',
            stage: installing ? 'downloading' : 'writing_config',
            progress: installing ? 12 : 92,
            message: installing ? '正在下载 demo-gcc v1' : '正在写入 .config 和 SDK 包状态（共 1 项操作）',
            downloaded_bytes: installing ? 1048576 : 0,
            total_bytes: installing ? 8388608 : null,
            download_speed: installing ? 524288 : 0,
            current_package: installing ? 'demo-gcc' : null,
            current_version: installing ? 'v1' : null,
            current_action: installing ? 'install' : 'write_config',
            operation_index: 1,
            operation_total: 1,
            operations: [{
              action: installing ? 'install' : 'remove',
              name: 'demo-gcc',
              from_version: installing ? null : 'v1',
              to_version: installing ? 'v1' : null,
              version: installing ? null : 'v1',
              status: 'running',
              stage: installing ? 'downloading' : 'writing_config',
              progress: installing ? 12 : 92,
              message: installing ? '正在下载 demo-gcc v1' : '正在写入配置',
              downloaded_bytes: installing ? 1048576 : 0,
              total_bytes: installing ? 8388608 : null,
              download_speed: installing ? 524288 : 0,
            }],
            error: null,
          },
        },
      })
      return
    }
    await route.fulfill({
      json: {
        data: {
          task_id: 'task-e2e',
          plan_id: taskPlanId,
          status: 'succeeded',
          stage: 'completed',
          progress: 100,
          message: 'SDK 更新完成，共 1 项操作',
          downloaded_bytes: taskPlanId === 'remove-plan' ? 0 : 8388608,
          total_bytes: taskPlanId === 'remove-plan' ? null : 8388608,
          download_speed: taskPlanId === 'remove-plan' ? 0 : 524288,
          operation_index: 1,
          operation_total: 1,
          operations: [{ action: taskPlanId === 'remove-plan' ? 'remove' : 'install', name: 'demo-gcc', version: 'v1', to_version: taskPlanId === 'remove-plan' ? null : 'v1', status: 'succeeded', stage: 'completed', progress: 100, message: '已完成' }],
          error: null,
          snapshot: taskSnapshot,
        },
      },
    })
  })

  await page.goto(authenticatedState ? new URL('/', launchUrl).toString() : launchUrl)
  await page.locator('.sidebar-footer').getByText('设置', { exact: true }).click()
  await page.getByRole('tab', { name: 'SDK 管理' }).click()
  await expect(page.getByRole('heading', { name: 'demo-gcc' })).toBeVisible()
  await expect(page.getByText('Env 会根据使用的工具链命令名称，自动从已安装的工具链中探测并使用匹配项。', { exact: true })).toBeVisible()
  await page.locator('.sdk-list-row .el-checkbox').click()
  const previewButton = page.locator('.sdk-toolbar .sdk-primary-action')
  const previewImmediateStyle = await previewButton.evaluate((element) => {
    const computed = getComputedStyle(element)
    return { color: computed.color, transitionProperty: computed.transitionProperty }
  })
  expect(previewImmediateStyle.color).toBe('rgb(255, 255, 255)')
  expect(previewImmediateStyle.transitionProperty.split(',').map((property) => property.trim())).not.toContain('color')
  await expect(previewButton).toHaveCSS('background-color', 'rgb(15, 118, 110)')
  await expect(previewButton).toHaveCSS('color', 'rgb(255, 255, 255)')
  await page.getByRole('button', { name: '预览变更' }).click()
  await expect(page.getByText('demo-gcc · 安装 v1')).toBeVisible()
  const applyButton = page.getByRole('button', { name: '应用更新' })
  await expect(applyButton).toBeEnabled()
  await expect(applyButton).toHaveCSS('background-color', 'rgb(15, 118, 110)')
  await expect(applyButton).toHaveCSS('border-color', 'rgb(15, 118, 110)')
  await expect(applyButton).toHaveCSS('color', 'rgb(255, 255, 255)')
  await expect(applyButton).toHaveCSS('transition-property', 'background-color, border-color, box-shadow, opacity')
  await page.getByRole('tab', { name: '常规' }).click()
  await page.getByText('深色', { exact: true }).click()
  await page.getByRole('tab', { name: 'SDK 管理' }).click()
  await expect(previewButton).toHaveCSS('background-color', 'rgb(115, 214, 203)')
  await expect(previewButton).toHaveCSS('color', 'rgb(16, 37, 34)')
  await expect(applyButton).toHaveCSS('background-color', 'rgb(115, 214, 203)')
  await expect(applyButton).toHaveCSS('border-color', 'rgb(115, 214, 203)')
  await expect(applyButton).toHaveCSS('color', 'rgb(16, 37, 34)')
  const applyPromise = applyButton.click()
  await expect(page.locator('.sdk-task-message').filter({ hasText: '正在下载 demo-gcc v1' })).toBeVisible()
  await expect(page.locator('.sdk-task-download').getByText('下载 1 MB / 8 MB')).toBeVisible()
  await expect(page.locator('.sdk-task-download').getByText('速度 512 KB/s')).toBeVisible()
  await expect(page.getByText('操作 1 / 1')).toBeVisible()
  await expect(page.getByRole('button', { name: '取消更新' })).toBeVisible()
  await page.getByRole('button', { name: '取消更新' }).click()
  await expect(page.getByText('更新已取消', { exact: true })).toBeVisible()
  await applyPromise
  await expect(applyButton).toBeEnabled()
  await applyButton.click()
  await expect(page.getByText('更新完成', { exact: true })).toBeVisible()
  await expect(page.getByText('实际 v1')).toBeVisible()

  await page.locator('.sdk-list-row .el-checkbox').click()
  await page.getByRole('button', { name: '预览变更' }).click()
  await expect(page.getByText('demo-gcc · 移除 v1')).toBeVisible()
  await page.getByRole('button', { name: '应用更新' }).click()
  await expect(page.getByText('确认删除 SDK 包')).toBeVisible()
  await page.getByRole('button', { name: '确认删除' }).click()
  await expect(page.getByText('实际 未安装')).toBeVisible()
  await context.close()
})

test('local toolchain settings manage sdk_cfg.json', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())
  await page.locator('.sidebar-footer').getByText('设置', { exact: true }).click()
  await expect(page.getByText('文件资源管理器右键菜单', { exact: true })).toHaveCount(0)
  await page.getByRole('tab', { name: '本地工具链配置' }).click()
  await expect(page.getByText('sdk_cfg.json', { exact: false })).toBeVisible()
  await expect(page.getByText('Env 会优先使用名称匹配的工具链。', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '添加工具链' }).click()
  const dialog = page.getByRole('dialog', { name: '添加本地工具链' })
  await dialog.getByLabel('名称').fill('demo-gcc')
  await dialog.getByLabel('工具链路径').fill('/tmp/demo-gcc/bin')
  await dialog.getByLabel('说明').fill('测试工具链')
  await dialog.getByRole('button', { name: '保存配置' }).click()
  await expect(page.locator('.toolchain-list-row').getByText('demo-gcc', { exact: true })).toBeVisible()
  await page.locator('.toolchain-list-row').getByRole('button', { name: '编辑' }).click()
  const editDialog = page.getByRole('dialog', { name: '编辑本地工具链' })
  await editDialog.getByLabel('工具链路径').fill('/tmp/demo-gcc-updated/bin')
  await editDialog.getByRole('button', { name: '保存修改' }).click()
  await expect(page.locator('.toolchain-list-row').getByText('/tmp/demo-gcc-updated/bin', { exact: true })).toBeVisible()
  await page.locator('.toolchain-list-row').getByRole('button', { name: '删除' }).click()
  await expect(page.getByText('确认删除工具链配置')).toBeVisible()
  await page.getByRole('button', { name: '确认删除' }).click()
  await expect(page.getByText('尚未配置本地工具链')).toBeVisible()
  await context.close()
})

test('keep-alive plugin preserves iframe state while navigating', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())
  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await page.getByRole('tab', { name: '本地安装' }).click()
  await page.locator('.local-upload-zone input[type="file"]').setInputFiles(keepAlivePackage)
  await expect(page.locator('.package-review').getByRole('heading', { name: 'Quality Gate' })).toBeVisible()
  await page.locator('.package-review').getByText('我已确认来源并接受未签名包风险', { exact: true }).click()
  await page.getByRole('button', { name: '安装本地包' }).click()

  await setPluginSidebar(page, 'Quality Gate', true)
  await setPluginSidebar(page, 'Build Insight', true)
  const qualityCard = page.locator('.installed-card').filter({ hasText: 'Quality Gate' })
  await expect(qualityCard).toBeVisible()
  await openInstalledPlugin(page, 'Quality Gate')
  const qualityFrame = page.locator('iframe[title="Quality Gate"]')
  const stateInput = qualityFrame.contentFrame().getByLabel('页面状态')
  await expect(stateInput).toBeVisible()
  await stateInput.fill('保留此状态')

  await page.locator('.nav-entry').filter({ hasText: 'Build Insight' }).click()
  await expect(page.locator('iframe[title="Build Insight"]')).toBeVisible()
  const firstDefaultFrame = await page.locator('iframe[title="Build Insight"]').elementHandle()
  await page.locator('.nav-entry').filter({ hasText: 'Quality Gate' }).click()
  await expect(stateInput).toHaveValue('保留此状态')
  await page.locator('.nav-entry').filter({ hasText: 'Build Insight' }).click()
  await expect(page.locator('iframe[title="Build Insight"]')).toBeVisible()
  expect(await page.evaluate((frame) => frame !== document.querySelector('iframe[title="Build Insight"]'), firstDefaultFrame)).toBe(true)

  await page.locator('.sidebar-footer').getByText('插件中心', { exact: true }).click()
  await page.locator('.nav-entry').filter({ hasText: 'Quality Gate' }).click()
  await expect(stateInput).toHaveValue('保留此状态')

  const retainedFrame = await qualityFrame.elementHandle()
  expect(retainedFrame).not.toBeNull()
  await page.locator('.sidebar-footer').getByText('插件中心', { exact: true }).click()
  const qualityCardAfterNavigation = page.locator('.installed-card').filter({ hasText: 'Quality Gate' })
  await qualityCardAfterNavigation.getByRole('button', { name: '更多插件操作' }).click()
  await page.getByRole('menuitem', { name: '禁用' }).click()
  await expect(qualityCardAfterNavigation.getByText('已禁用', { exact: true })).toBeVisible()
  await expect(page.locator('iframe[title="Quality Gate"]')).toHaveCount(0)

  await qualityCardAfterNavigation.getByRole('button', { name: '更多插件操作' }).click()
  await page.getByRole('menuitem', { name: '启用' }).click()
  await expect(qualityCardAfterNavigation.getByText('已启用', { exact: true })).toBeVisible()
  await openInstalledPlugin(page, 'Quality Gate')
  await expect(qualityFrame).toBeVisible()
  expect(await page.evaluate((frame) => frame !== document.querySelector('iframe[title="Quality Gate"]'), retainedFrame)).toBe(true)

  await context.close()
})

test('plugin opens in a new window and returns to the sidebar when closed', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())
  await setPluginSidebar(page, 'Build Insight', true)
  await setPluginSidebar(page, 'Quality Gate', true)
  await page.goto(new URL('/', launchUrl).toString())

  const sidebar = page.locator('.plugin-navigation')
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(1)

  const popupPromise = context.waitForEvent('page')
  await sidebar.getByRole('button', { name: '在新窗口打开 Build Insight' }).click()
  const popup = await popupPromise
  await expect(popup).toHaveURL(/plugin=org\.rt-thread\.build-insight/)
  await expect(popup).toHaveURL(/popout=1/)
  await expect(popup.locator('#env-sidebar')).toHaveCount(0)
  const popupFrame = popup.locator('iframe[title="Build Insight"]')
  await expect(popupFrame.contentFrame().getByRole('heading', { name: '固件构建分析' })).toBeVisible()
  await expect(popupFrame.contentFrame().getByText('SDK 1.0.0')).toBeVisible()
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(0)

  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  const card = page.locator('.installed-card').filter({ hasText: 'Build Insight' })
  await expect(card.getByRole('button', { name: '定位窗口' })).toBeVisible()
  const mainUrlBeforeFocus = page.url()
  await card.getByRole('button', { name: '定位窗口' }).click()
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(0)
  expect(page.url()).toBe(mainUrlBeforeFocus)
  await expect(page.getByRole('heading', { name: '插件中心', exact: true })).toBeVisible()

  await popup.close()
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(1)
  await expect(card.getByRole('button', { name: '定位窗口' })).toHaveCount(0)

  // Session plugins are restored after the main window refreshes as well.
  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  const qualityCard = page.locator('.installed-card').filter({ hasText: 'Quality Gate' })
  await qualityCard.getByRole('button', { name: '打开' }).click()
  const qualityDialog = page.getByRole('dialog', { name: '打开 Quality Gate' })
  await qualityDialog.getByText('在新窗口中打开，并从左边栏临时移除', { exact: true }).click()
  const sessionPopupPromise = context.waitForEvent('page')
  await qualityDialog.getByRole('button', { name: '打开' }).click()
  const sessionPopup = await sessionPopupPromise
  await expect(sessionPopup).toHaveURL(/plugin=org\.env-community\.quality-gate/)
  await expect(sessionPopup).toHaveURL(/popout=1/)
  await page.reload()
  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await expect(page.locator('.installed-card').filter({ hasText: 'Quality Gate' })).toBeVisible()
  await expect(page.locator('.sidebar-plugin-row').filter({ hasText: 'Quality Gate' })).toHaveCount(0)
  await sessionPopup.close()
  await expect(page.locator('.sidebar-plugin-row').filter({ hasText: 'Quality Gate' })).toHaveCount(1)

  // Opening from the dialog also supports the new-window option.
  await card.getByRole('button', { name: '打开' }).click()
  const openDialog = page.getByRole('dialog', { name: '打开 Build Insight' })
  await openDialog.getByText('在新窗口中打开，并从左边栏临时移除', { exact: true }).click()
  const secondPopupPromise = context.waitForEvent('page')
  await openDialog.getByRole('button', { name: '打开' }).click()
  const secondPopup = await secondPopupPromise
  await expect(secondPopup).toHaveURL(/popout=1/)
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(0)
  await secondPopup.close()
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(1)
  await context.close()
})


test('sidebar switch saves the plugin preference across a fresh start', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())
  await setPluginSidebar(page, 'Build Insight', false)
  await setPluginSidebar(page, 'Quality Gate', false)
  await page.goto(new URL('/', launchUrl).toString())
  const sidebar = page.locator('.plugin-navigation')
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(0)
  await expect(sidebar.getByText('Quality Gate', { exact: true })).toHaveCount(0)

  await setPluginSidebar(page, 'Quality Gate', true)
  await page.goto(new URL('/', launchUrl).toString())
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(0)
  await expect(sidebar.getByText('Quality Gate', { exact: true })).toHaveCount(1)

  // Opening a plugin without the switch does not add it to the sidebar.
  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await page.getByRole('tab', { name: '已安装' }).click()
  await openInstalledPlugin(page, 'Build Insight')
  await page.getByRole('button', { name: '项目首页', exact: true }).click()
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(0)

  await setPluginSidebar(page, 'Quality Gate', false)
  await page.goto(new URL('/', launchUrl).toString())
  await expect(sidebar.getByText('Quality Gate', { exact: true })).toHaveCount(0)
  await context.close()
})

test('opening a plugin can switch the plugin or Env working directory', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())

  const pluginDirectory = resolve(temporaryRoot, 'plugin-workspace')
  const envDirectory = resolve(temporaryRoot, 'env-workspace')
  await mkdir(pluginDirectory, { recursive: true })
  await mkdir(envDirectory, { recursive: true })

  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await page.getByRole('tab', { name: '已安装' }).click()

  await page.locator('.installed-card').filter({ hasText: 'Quality Gate' }).getByRole('button', { name: '打开' }).click()
  const pluginDialog = page.getByRole('dialog', { name: '打开 Quality Gate' })
  await pluginDialog.getByText('仅切换该插件路径', { exact: true }).click()
  await pluginDialog.getByPlaceholder('目标目录的绝对路径').fill(pluginDirectory)
  await pluginDialog.getByRole('button', { name: '打开' }).click()
  await expect(pluginDialog).toHaveCount(0)

  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await page.getByRole('tab', { name: '已安装' }).click()
  await expect(
    page.locator('.installed-card').filter({ hasText: 'Quality Gate' }).getByText(`当前路径：${pluginDirectory}`),
  ).toBeVisible()
  await expect(
    page.locator('.installed-card').filter({ hasText: 'Build Insight' }).getByText(`当前路径：${pluginDirectory}`),
  ).toHaveCount(0)

  await page.locator('.installed-card').filter({ hasText: 'Build Insight' }).getByRole('button', { name: '打开' }).click()
  const envDialog = page.getByRole('dialog', { name: '打开 Build Insight' })
  await envDialog.getByText('切换 Env 当前路径', { exact: true }).click()
  await envDialog.getByPlaceholder('目标目录的绝对路径').fill(envDirectory)
  await envDialog.getByRole('button', { name: '打开' }).click()
  await expect(envDialog).toHaveCount(0)

  await page.getByRole('button', { name: '插件中心', exact: true }).click()
  await page.getByRole('tab', { name: '已安装' }).click()
  await expect(
    page.locator('.installed-card').filter({ hasText: 'Build Insight' }).getByText(`当前路径：${envDirectory}`),
  ).toBeVisible()
  await expect(
    page.locator('.installed-card').filter({ hasText: 'Quality Gate' }).getByText(`当前路径：${pluginDirectory}`),
  ).toBeVisible()

  await page.getByRole('button', { name: '项目首页', exact: true }).click()
  await expect(page.locator('.workspace-path')).toHaveText(envDirectory)
  await context.close()
})

test('closing the main window keeps the popout alive and closing the popout restores the sidebar', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())
  await setPluginSidebar(page, 'Build Insight', true)
  const sidebar = page.locator('.plugin-navigation')
  const resident = sidebar.locator('.sidebar-plugin-row').filter({ hasText: 'Build Insight' })
  await expect(resident).toHaveCount(1)

  const popupPromise = context.waitForEvent('page')
  await resident.getByRole('button', { name: '在新窗口打开 Build Insight' }).click()
  const popup = await popupPromise
  await expect(popup.locator('iframe[title="Build Insight"]').contentFrame().getByRole('heading', { name: '固件构建分析' })).toBeVisible()
  await expect(sidebar.getByText('Build Insight', { exact: true })).toHaveCount(0)

  await page.close()
  await popup.waitForTimeout(2500)
  await expect(popup.locator('iframe[title="Build Insight"]').contentFrame().getByRole('heading', { name: '固件构建分析' })).toBeVisible()
  expect(serverProcess.exitCode).toBeNull()

  const reopened = await context.newPage()
  await reopened.goto(new URL('/', launchUrl).toString())
  await expect(reopened.locator('.plugin-navigation').getByText('Build Insight', { exact: true })).toHaveCount(0)
  await reopened.getByRole('button', { name: '插件中心', exact: true }).click()
  await expect(reopened.locator('.installed-card').filter({ hasText: 'Build Insight' }).getByRole('button', { name: '定位窗口' })).toBeVisible()
  await popup.close()
  await expect(reopened.locator('.plugin-navigation').getByText('Build Insight', { exact: true })).toHaveCount(1)
  lifecycleContext = context
})

test('sidebar exit confirms and Ctrl+W shuts down the WebUI service', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, storageState: authenticatedState })
  const page = await context.newPage()
  await page.goto(new URL('/', launchUrl).toString())
  await page.locator('.sidebar-footer').getByRole('button', { name: '退出 WebUI' }).click()
  await expect(page.getByText('关闭后 Env WebUI 服务将退出，当前页面也会关闭。是否继续？', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '取消' }).click()
  await expect(page.getByText('关闭后 Env WebUI 服务将退出，当前页面也会关闭。是否继续？', { exact: true })).toHaveCount(0)
  await page.keyboard.press('Control+W')
  await expect.poll(() => serverProcess.exitCode, { timeout: 5000 }).not.toBeNull()
  await context.close()
})
