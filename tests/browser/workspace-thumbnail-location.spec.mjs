import { startCoverage, saveCoverage } from '../../tools/vendor/browser-coverage.mjs';
import { test, expect } from './fixtures.mjs';
import { seedConcept } from './concept-inventory.mjs';

// #320 Thumbnail location (D196–D201, the approved 320 mock) on the concept-shaped real fixture: the row in System ›
// Sources & scans reviews and runs Move thumbnails both ways, the review refuses a folder in place, and an unplugged
// thumbnail folder shows the notice whose Recreate folder brings it back. Since #685 the row offers the default folder
// or a folder name under a listed root, never a path. The hooks are thumbnail_location_fixture.py's.
const workspace = '/prompt_manager/workspace';
const NOTICE_KEY = 'pm_update_notice_dismissed';

test.beforeEach(async ({ page, request, browserName }) => {
    await startCoverage(page, browserName);
    await seedConcept(request);
    await expect(await request.post('/__test__/system/reset')).toBeOK();
    await expect(await request.post('/__test__/thumbnail-location', { data: { mode: 'source' } })).toBeOK();
    page.locationErrors = [];
    page.on('pageerror', error => page.locationErrors.push(error.message));
    await page.addInitScript(key => { if (location.protocol.startsWith('http')) localStorage.setItem(key, '3.2.0'); }, NOTICE_KEY);
});

test.afterEach(async ({ page, request, browserName }) => {
    await saveCoverage(page, browserName);
    await request.post('/__test__/thumbnail-location', { data: { mode: 'source' } });
    expect(page.locationErrors).toEqual([]);
});

const block = page => page.locator('#location-block');
const dialog = page => page.locator('dialog#modal[open]');

async function files(request) {
    const response = await request.get('/__test__/thumbnail-files');
    await expect(response).toBeOK();
    return response.json();
}

async function openSources(page) {
    await page.goto(`${workspace}#/system/sources`);
    await expect(block(page).locator('#location-status')).not.toHaveText('');
}

/** Review the row's choice and start the move; resolves once its job view says it finished. */
async function moveFromRow(page) {
    const planned = page.waitForResponse(response => response.url().endsWith('/images/thumbnails/plan')
        && response.request().method() === 'POST');
    await block(page).getByRole('button', { name: 'Review move…' }).click();
    expect((await planned).status()).toBe(200);
    await expect(dialog(page).locator('h2')).toHaveText('Move thumbnails');
    await dialog(page).getByRole('button', { name: 'Move thumbnails' }).click();
    await expect(page.locator('#workspace-main h1')).toHaveText('Move thumbnails');
    await expect(page.locator('#workspace-main')).toContainText('Thumbnails moved to');
}

test('the row moves thumbnails into one folder and back', async ({ page, request }) => {
    await openSources(page);
    const row = block(page);
    await expect(row.getByRole('radio', { name: /Inside each source/ })).toBeChecked();
    await expect(row.locator('#location-status')).toHaveText('Now: inside each source.');
    await expect(row.getByRole('button', { name: 'Review move…' })).toHaveAttribute('aria-disabled', 'true');
    await expect(row.getByLabel('Location', { exact: true })).toBeDisabled();

    await row.getByRole('radio', { name: /One folder/ }).check();
    await expect(row.getByLabel('Location', { exact: true })).toBeEnabled();
    await expect(row.getByLabel('Location', { exact: true })).toHaveValue('default');
    await expect(row.getByLabel('Location', { exact: true }).locator('option:checked')).toHaveText(/^Default folder, .*data[\\/]thumbnails$/);
    await expect(row.getByLabel('Folder name')).toBeHidden();
    await expect(row.locator('#location-roots-hint')).toBeHidden();
    await expect(row.locator('#location-status')).toHaveText(/^Now: inside each source\. The suggested folder is next to your library/);
    await expect(row.getByRole('button', { name: 'Review move…' })).toHaveAttribute('aria-disabled', 'false');
    await moveFromRow(page);
    await expect(page.locator('#job-phase')).toHaveText(/^Thumbnails are now read from the new location/);
    const moved = await files(request);
    expect(moved.folder.length).toBeGreaterThan(0);
    expect(moved.folder.every(name => /^[a-z0-9_-]+-[0-9a-f]{8}\//.test(name))).toBe(true);
    expect(moved.source_thumbnails).toBe(false);

    // Images shows thumbnails served from the folder.
    const served = page.waitForResponse(response => response.url().includes('/images/serve/thumbnails/')
        && response.status() === 200);
    await page.goto(`${workspace}#/images`);
    await served;

    await openSources(page);
    await expect(block(page).locator('#location-status')).toHaveText(/^Now: one folder, .*data[\\/]thumbnails\. Using the default folder/);
    await block(page).getByRole('radio', { name: /Inside each source/ }).check();
    await moveFromRow(page);
    const back = await files(request);
    expect(back.source_thumbnails).toBe(true);
    expect(back.folder_exists).toBe(false);
});

test('a folder name the server refuses is explained under the fields', async ({ page, request }) => {
    const { custom_root: root } = await files(request);
    await openSources(page);
    const row = block(page);
    await row.getByRole('radio', { name: /One folder/ }).check();
    await row.getByLabel('Location', { exact: true }).selectOption({ label: root });
    const name = row.getByLabel('Folder name');
    await expect(name).toBeEnabled();
    await expect(row.getByRole('button', { name: 'Review move…' })).toHaveAttribute('aria-disabled', 'true');
    for (const refused of ['CON', '..', 'a/b']) {
        await name.fill(refused);
        const planned = page.waitForResponse(response => response.url().endsWith('/images/thumbnails/plan'));
        await row.getByRole('button', { name: 'Review move…' }).click();
        expect((await planned).status()).toBe(400);
        await expect(row.locator('#location-problem')).toHaveText('Choose the default folder or a folder name under one '
            + 'of the folders listed in PROMPT_MANAGER_THUMBNAIL_ROOTS.');
        await expect(name).toHaveAttribute('aria-invalid', 'true');
        await expect(name).toHaveAttribute('aria-describedby', 'location-problem');
        await expect(name).toBeFocused();
        await expect(dialog(page)).toHaveCount(0);
    }
    await name.fill('thumbs-2');
    await expect(row.locator('#location-problem')).toHaveText('');
    expect((await files(request)).folder_exists).toBe(false);
});

test('with no folder listed the row names the variable and offers the default only', async ({ page, request }) => {
    await expect(await request.post('/__test__/thumbnail-roots', { data: { listed: false } })).toBeOK();
    await openSources(page);
    const row = block(page);
    await expect(row.locator('#location-roots-hint')).toHaveText('To keep thumbnails in another folder, list the folder '
        + 'that holds it in PROMPT_MANAGER_THUMBNAIL_ROOTS and restart ComfyUI.');
    await row.getByRole('radio', { name: /One folder/ }).check();
    await expect(row.getByLabel('Location', { exact: true }).locator('option')).toHaveText([/^Default folder, .*data[\\/]thumbnails$/]);
    await expect(row.getByLabel('Folder name')).toBeHidden();
    await expect(row.getByRole('button', { name: 'Review move…' })).toHaveAttribute('aria-disabled', 'false');
});

test('a custom folder from an earlier version keeps working and can be left (#685 round 7)', async ({ page, request }) => {
    const set = await request.post('/__test__/thumbnail-location', { data: { mode: 'kept' } });
    expect((await set.json()).available).toBe(true);
    await openSources(page);
    const row = block(page);
    await expect(page.locator('#unavailable-notice')).toHaveCount(0);
    await expect(row.locator('#location-status')).toHaveText(/^Now: one folder, .*thumbs\. It is outside the allowed folders and keeps working\. To choose it again after moving away, list the folder that holds it in PROMPT_MANAGER_THUMBNAIL_ROOTS and restart ComfyUI\.$/);
    await row.getByRole('radio', { name: /Inside each source/ }).check();
    const planned = page.waitForResponse(response => response.url().endsWith('/thumbnails/plan'));
    await row.getByRole('button', { name: 'Review move…' }).click();
    expect((await planned).status()).toBe(200);
    await expect(dialog(page)).toContainText('Nothing. The old folder is not an allowed folder, so it is left in place as it is.');
});

test('an unplugged folder shows the notice and Recreate folder brings it back', async ({ page, request }) => {
    await expect(await request.post('/__test__/thumbnail-location', { data: { mode: 'folder' } })).toBeOK();
    const removed = await request.post('/__test__/thumbnail-folder/remove');
    expect((await removed.json()).available).toBe(false);
    await openSources(page);
    const notice = page.locator('#unavailable-notice');
    await expect(notice.locator('h2')).toHaveText('The thumbnail folder is unavailable');
    await expect(notice).toContainText('is missing. Originals are shown and no thumbnails are written until it is back.');
    await expect(block(page).locator('#location-status')).toHaveText(/· unavailable\. Originals are shown\.$/);
    await notice.getByRole('button', { name: 'Recreate folder' }).click();
    await expect(dialog(page).locator('h2')).toHaveText('Recreate the thumbnail folder?');
    const recreated = page.waitForResponse(response => response.url().endsWith('/location/recreate'));
    await dialog(page).getByRole('button', { name: 'Recreate folder' }).click();
    expect((await recreated).status()).toBe(200);
    await expect(notice).toHaveCount(0);
    await expect(block(page).locator('#location-status')).toHaveText(/^Now: one folder, .*thumbs\.$/);
});

test('a folder of your own needs the confirmation before it moves', async ({ page, request }) => {
    const { custom_path: custom, custom_root: root, custom_name: name } = await files(request);
    await openSources(page);
    const row = block(page);
    await row.getByRole('radio', { name: /One folder/ }).check();
    await row.getByLabel('Location', { exact: true }).selectOption({ label: root });
    await row.getByLabel('Folder name').fill(name);
    await row.getByRole('button', { name: 'Review move…' }).click();
    const review = dialog(page);
    await expect(review.locator('dt')).toContainText(['From', 'To', 'Thumbnails', 'Free space', 'Removed after the move']);
    await expect(review.locator('dd').nth(1)).toHaveText(`${custom} (new folder)`);
    const move = review.getByRole('button', { name: 'Move thumbnails' });
    await expect(move).toHaveAttribute('aria-disabled', 'true');
    await review.getByRole('checkbox', { name: /may create its own folders/ }).check();
    await expect(move).toHaveAttribute('aria-disabled', 'false');
    await move.click();
    await expect(page.locator('#workspace-main')).toContainText('Thumbnails moved to');
    expect((await files(request)).folder.length).toBeGreaterThan(0);
});

test('another folder’s marker offers Use this folder', async ({ page, request }) => {
    await expect(await request.post('/__test__/thumbnail-location', { data: { mode: 'folder' } })).toBeOK();
    await expect(await request.post('/__test__/thumbnail-folder/foreign')).toBeOK();
    await openSources(page);
    const notice = page.locator('#unavailable-notice');
    await expect(notice).toContainText('holds another thumbnail folder');
    await notice.getByRole('button', { name: 'Use this folder' }).click();
    await expect(notice).toHaveCount(0);
    await expect(block(page).locator('#location-status')).toHaveText(/^Now: one folder, .*thumbs\.$/);
});

test('Overview shows the notice and Change location opens the row', async ({ page, request }) => {
    await expect(await request.post('/__test__/thumbnail-location', { data: { mode: 'folder' } })).toBeOK();
    const removed = await request.post('/__test__/thumbnail-folder/remove');
    expect((await removed.json()).available).toBe(false);
    await page.goto(`${workspace}#/system/overview`);
    const notice = page.locator('#unavailable-notice');
    await expect(notice.locator('h2')).toHaveText('The thumbnail folder is unavailable');
    await notice.getByRole('button', { name: 'Change location' }).click();
    await expect(page).toHaveURL(/#\/system\/sources$/);
    const sourcesNotice = page.locator('#unavailable-notice');
    await sourcesNotice.getByRole('button', { name: 'Change location' }).click();
    await expect(block(page).getByRole('radio', { name: /One folder/ })).toBeChecked();
    await expect(block(page).getByLabel('Location', { exact: true })).toBeFocused();
});

test('Overview’s Use this folder takes the folder and the notice goes', async ({ page, request }) => {
    await expect(await request.post('/__test__/thumbnail-location', { data: { mode: 'folder' } })).toBeOK();
    await expect(await request.post('/__test__/thumbnail-folder/foreign')).toBeOK();
    await page.goto(`${workspace}#/system/overview`);
    const notice = page.locator('#unavailable-notice');
    await expect(notice).toContainText('holds another thumbnail folder');
    const adopted = page.waitForResponse(response => response.url().endsWith('/location/adopt'));
    await notice.getByRole('button', { name: 'Use this folder' }).click();
    expect((await adopted).status()).toBe(200);
    await expect(notice).toHaveCount(0);
});

test('Thumbnail maintenance removes the thumbnails of removed sources in folder mode', async ({ page, request }) => {
    await expect(await request.post('/__test__/thumbnail-location', { data: { mode: 'folder' } })).toBeOK();
    await expect(await request.post('/__test__/thumbnail-folder/unlisted')).toBeOK();
    await openSources(page);
    const generation = page.locator('#workspace-main .operation').filter({ hasText: 'Thumbnail generation' });
    await generation.getByRole('button', { name: 'Review options' }).click();
    const scope = dialog(page).locator('#thumb-mode');
    await expect(scope.locator('option')).toHaveText(['Missing thumbnails only', 'Rebuild all (explicit opt-in)',
        'Convert outdated (removes older formats)', 'Remove thumbnails of removed sources']);
    await scope.selectOption('prune');
    await expect(dialog(page).locator('[role=status]')).toHaveText(
        /^1 source no longer listed: 1 thumbnail \(.+\) are removed\.$/);
    await expect(dialog(page).locator('dl.meta-grid dt')).toHaveText(['gone-0123abcd']);
    await expect(dialog(page)).toContainText('If a source comes back, its thumbnails are made again as you browse.');
    await scope.selectOption('missing');
    await expect(dialog(page).locator('dl.meta-grid')).toBeHidden();
    await scope.selectOption('prune');
    await dialog(page).getByRole('button', { name: 'Start' }).click();
    await expect(page.locator('#workspace-main h1')).toHaveText('Remove thumbnails of removed sources');
    await expect(page.locator('#workspace-main')).toContainText('1 thumbnails removed');
});

test('a disk without the space shows the review but cannot move', async ({ page, request }) => {
    await expect(await request.post('/__test__/thumbnail-space/full')).toBeOK();
    await openSources(page);
    const row = block(page);
    await row.getByRole('radio', { name: /One folder/ }).check();
    const planned = page.waitForResponse(response => response.url().endsWith('/images/thumbnails/plan'));
    await row.getByRole('button', { name: 'Review move…' }).click();
    expect((await planned).status()).toBe(507);
    const review = dialog(page);
    await expect(review.locator('.review-refusal')).toHaveText(/^There is not enough space for the thumbnails: 1 B free/);
    await expect(review.getByRole('button', { name: 'Move thumbnails' })).toHaveAttribute('aria-disabled', 'true');
    await review.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog(page)).toHaveCount(0);
});
