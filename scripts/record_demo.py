"""Record the built timetable app with Playwright, a synthetic profile and a safe results replay."""

import argparse
import csv
from pathlib import Path
import json
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import wrap
from threading import Thread
from time import monotonic
import wave
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.application import TimetableApplication
from backend.profiles import ProfileStore
from backend.profiles.experiments import ExperimentStore
from backend.web import create_server


DEMO = ROOT / 'docs' / 'demo'
SAMPLE = ROOT / 'sample_data' / 'university-demo'
MEDIA = ROOT / 'docs' / 'media'
LENGTH = 273
VIEWPORT = {'width': 1920, 'height': 1080}
LEAD = 1.2
LABELS = {
    'welcome': ('01 · INTRODUCTION', 'Smart Time Table Generator', 'Build, validate, and optimise a university timetable.'),
    'problem': ('01 · INTRODUCTION', 'The scheduling problem', 'Allocate weekly meetings without overlapping rooms, instructors, or sections.'),
    'profiles': ('02 · SAVED PROFILES', 'Bahria University · Fall 2026 · revision 3', 'The source profile is already saved locally. This public walkthrough uses a separate fictional profile.'),
    'saved': ('02 · SAVED PROFILES', 'University Demo is already imported', 'Saved profiles retain their calendars, teaching requirements, room policies, and revisions.'),
    'reference': ('03 · GENERATION', 'Reference mode', 'Reuse legal baseline placements and repair the rest.'),
    'scratch': ('03 · GENERATION', 'Scratch mode', 'Construct the starting timetable without the published placements.'),
    'timetable': ('03 · GENERATION', 'Inspect the generated week', 'Read day, time, room, course, instructor, and section. Change the view with the filters.'),
    'validation': ('04 · VALIDATION', 'Zero configured hard violations', 'Checks cover clashes, room type, capacities, and the required meeting spans.'),
    'lab-capacity': ('04 · VALIDATION', 'Room availability is provisional', 'Unknown lab periods can contribute to possible capacity, but not to confirmed capacity.'),
    'lab': ('05 · COMPARISON LAB', 'Open a saved revision 3 experiment', 'Bahria Fall 2026 · full modelled term · Reference mode · aggregate replay.'),
    'results': ('05 · COMPARISON LAB', 'Compare the same seeds and budget', 'GA won 10/10 pairs in this Reference run. Scope: 235 modelled BSCS, BSIT, and BSAI meetings.'),
    'convergence': ('05 · COMPARISON LAB', 'GA recombines · SA explores one schedule', 'Convergence plots show mean best penalty at each evaluation; lower is better.'),
    'timetable-export': ('06 · EXPORTS', 'Download the timetable CSV', 'Clearing the filters exports all 19 fictional meetings.'),
    'experiment-export': ('06 · EXPORTS', 'Download experiment CSV and Word report', 'Exports use the saved results. This replay omits private timetable rows.'),
    'conclusion': ('06 · CONCLUSION', 'A checked timetable, with evidence', 'Compare search methods, preserve timetable revisions, and keep assumptions visible.'),
}

VOICE_SCRIPT = r'''
param([string]$InputFile, [string]$Directory, [string]$Voice)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
$speaker.SelectVoice($Voice)
$speaker.Rate = 0
$format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(22050,
  [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
  [System.Speech.AudioFormat.AudioChannel]::Mono)
try {
    $segments = Get-Content $InputFile -Encoding UTF8 -Raw | ConvertFrom-Json
    foreach ($segment in $segments) {
        $speaker.SetOutputToWaveFile((Join-Path $Directory ($segment[0] + '.wav')), $format)
        $speaker.Speak($segment[1])
        $speaker.SetOutputToNull()
    }
} finally { $speaker.Dispose() }
'''


def timeline():
    text = (DEMO / 'narration-script.md').read_text(encoding='utf-8')
    cues = [(60 * int(minutes) + int(seconds), key, ' '.join(body.split()))
            for minutes, seconds, key, body in re.findall(r'^### (\d\d):(\d\d) ([a-z-]+)\s*\n(.*?)(?=^### |\Z)', text, re.M | re.S)]
    if [key for _, key, _ in cues] != list(LABELS):
        raise ValueError('Narration sections do not match the demo timeline.')
    return cues


def make_audio(cues, directory, voice):
    source, script = directory / 'lines.json', directory / 'voice.ps1'
    source.write_text(json.dumps([(key, text) for _, key, text in cues]), encoding='utf-8')
    script.write_text(VOICE_SCRIPT, encoding='utf-8')
    subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
                    str(source), str(directory), voice], check=True)
    path = directory / 'narration.wav'
    rate = 22050
    durations = {}
    position = 0
    with wave.open(str(path), 'wb') as output:
        output.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        for index, (start, key, _) in enumerate(cues):
            after = cues[index + 1][0] if index + 1 < len(cues) else LENGTH
            with wave.open(str(directory / f'{key}.wav'), 'rb') as clip:
                if clip.getframerate() != rate or clip.getnchannels() != 1 or clip.getsampwidth() != 2:
                    raise ValueError('Unexpected local text-to-speech format.')
                frames = clip.getnframes()
                durations[key] = frames / rate
                if start + LEAD + durations[key] > after - .4:
                    raise ValueError(f'Narration for {key} is {durations[key]:.2f} s; shorten it to fit the cue.')
                offset = round((start + LEAD) * rate)
                output.writeframes(b'\0\0' * (offset - position))
                output.writeframes(clip.readframes(frames))
                position = offset + frames
        output.writeframes(b'\0\0' * (round(LENGTH * rate) - position))
    return path, durations


def write_captions(cues, durations, path):
    def clock(seconds):
        millis = round(seconds * 1000)
        minutes, millis = divmod(millis, 60000)
        seconds, millis = divmod(millis, 1000)
        return f'00:{minutes:02d}:{seconds:02d},{millis:03d}'

    index = 1
    entries = []
    for cue, (start, key, text) in enumerate(cues):
        end = cues[cue + 1][0] if cue + 1 < len(cues) else LENGTH
        available = durations.get(key, end - start - LEAD - .7)
        lines = wrap(text, 43, break_long_words=False, break_on_hyphens=False)
        segments = ['\n'.join(lines[i:i + 2]) for i in range(0, len(lines), 2)]
        size = sum(map(len, segments))
        elapsed = start + LEAD
        for segment in segments:
            after = elapsed + available * len(segment) / size
            entries.append(f'{index}\n{clock(elapsed)} --> {clock(after)}\n{segment}\n')
            elapsed = after
            index += 1
    path.write_text('\n'.join(entries), encoding='utf-8', newline='\n')


def stage_store(directory):
    def document(name):
        return json.loads((SAMPLE / f'{name}.json').read_text(encoding='utf-8'))

    profiles = ProfileStore(directory / 'profiles')
    profiles.initialize(seed_default=False)
    profiles.import_profile('university-demo/fall-2026', dataset=document('dataset'), policies=document('policies'),
                            curriculum=document('curriculum'), import_record={'adapter': 'canonical-json'}, is_default=True)
    experiments = ExperimentStore(profiles)
    replay = json.loads((DEMO / 'revision3-reference-replay.json').read_text(encoding='utf-8'))
    # The checked-in projection contains no placements. Save only in the temporary recording store.
    if any(run['timetable'] is not None for pair in replay['pairs'] for run in pair['runs']):
        raise ValueError('The demo may only load a replay without private timetable rows.')
    experiments._write(experiments._path(replay['id']), replay)
    return profiles, replay['id']


def animate(page, key, archive_id, check):
    def scroll(selector, y=70):
        loc = page.locator(selector)
        loc.wait_for(state='visible')
        loc.evaluate('(node, y) => window.scrollTo({top: scrollY + node.getBoundingClientRect().top - y, behavior: "smooth"})', y)
        page.wait_for_timeout(300 if check else 650)

    def button(selector):
        page.locator(selector).click()

    def shot(name):
        if check:
            MEDIA.mkdir(exist_ok=True)
            page.screenshot(path=MEDIA / f'demo-{name}.png', animations='disabled', style='#demo-caption { display: none; }')

    def download(selector, *, experiment=False, word=False):
        with page.expect_download() as response:
            button(selector)
        file = response.value.path()
        if word:
            with ZipFile(file) as archive:
                assert b'Paired-seed experimental report' in archive.read('word/document.xml')
        else:
            with file.open(encoding='utf-8-sig', newline='') as handle:
                rows = list(csv.DictReader(handle))
            if experiment:
                assert len(rows) == 20 and {row['algorithm'] for row in rows} == {'GA', 'SA'}
                assert all(row['hard_violations'] == '0' and row['candidate_evaluations'] == '60' for row in rows)
            else:
                assert len(rows) == 19 and all('DEMO' in row['course_code'] for row in rows)
        print(f'Checked download: {response.value.suggested_filename}', flush=True)

    if key == 'welcome':
        shot('dashboard')
    elif key == 'profiles':
        button('#nav-profiles')
        page.wait_for_function("document.querySelector('#selected-profile-info').textContent.includes('Configuration revision 1')")
    elif key == 'saved':
        shot('profiles')
    elif key == 'reference':
        button('#nav-run')
        page.locator('#programme').select_option('BSCS')
        page.locator('#algorithm').select_option('ga')
        button('#advanced-settings > summary')
        page.locator('#starting-reference').check()
    elif key == 'scratch':
        page.locator('#starting-scratch').check()
        button('#advanced-settings > summary')
        button('#generate')
        page.wait_for_function("document.querySelector('#metrics').textContent.includes('19/19') && document.querySelector('#metrics').textContent.includes('FEASIBLE PROVISIONAL')")
        scroll('#results', 90)
    elif key == 'timetable':
        page.locator('#filter-group').select_option('')
        page.wait_for_function("document.querySelectorAll('#schedule .meeting').length === 19")
        scroll('#results', 28)
        shot('timetable')
    elif key == 'validation':
        button('#validation-panel > summary')
        page.locator('#validation').get_by_text('Hard conflicts', exact=True).wait_for()
        if 'ROOM_AVAILABILITY_UNKNOWN' not in page.locator('#validation').inner_text():
            raise ValueError('Expected a provisional room availability warning in the demo.')
        scroll('#validation-panel', 90)
    elif key == 'lab-capacity':
        button('#room-capacity-panel > summary')
        scroll('#room-capacity-panel', 90)
    elif key == 'lab':
        button('#nav-comparison')
        page.wait_for_function('(id) => [...document.querySelector("#comparison-history").options].some(option => option.value === id)', arg=archive_id)
        page.locator('#comparison-history').select_option(archive_id)
    elif key == 'results':
        button('#comparison-open')
        page.wait_for_function("document.querySelector('#comparison-findings').textContent.includes('10 GA wins')")
        scroll('#comparison-results', 55)
        shot('comparison')
    elif key == 'convergence':
        chart = page.locator('#comparison-charts figure').filter(has=page.get_by_text('Convergence', exact=True))
        chart.wait_for()
        chart.evaluate('(node) => window.scrollTo({top: scrollY + node.getBoundingClientRect().top - 85, behavior: "smooth"})')
        page.wait_for_timeout(550)
        shot('convergence')
    elif key == 'timetable-export':
        button('#nav-run')
        scroll('#results', 80)
        download('#export')
    elif key == 'experiment-export':
        button('#nav-comparison')
        scroll('#comparison-results', 75)
        download('#comparison-csv', experiment=True)
        download('#comparison-docx', experiment=True, word=True)
    elif key == 'conclusion':
        button('#nav-run')


def capture(browser, origin, archive_id, directory, cues, *, check):
    # Allow local recording-only captions without changing the application's HTTP policy.
    options = {'viewport': VIEWPORT, 'device_scale_factor': 1, 'accept_downloads': True, 'bypass_csp': True}
    if not check:
        options.update(record_video_dir=str(directory), record_video_size=VIEWPORT)
    context = browser.new_context(**options)
    try:
        page = context.new_page()
        start = monotonic()
        page.goto(origin, wait_until='domcontentloaded')
        page.wait_for_function("document.querySelector('#profile-context').textContent.includes('University Demo')")
        page.add_style_tag(content='''html { zoom: 1.17; }
            #comparison-best, #comparison-pairs button { display: none !important; }
            #demo-caption { position: fixed; z-index: 10; bottom: 26px; left: 50%; transform: translateX(-50%);
                width: min(1090px, 90vw); box-sizing: border-box; padding: 18px 28px; line-height: 1.35;
                background: #113c39; color: white; border: 1px solid #679b8b; border-left: 5px solid #9ee2bc;
                border-radius: 9px; box-shadow: 0 4px 24px #0c302b3b; pointer-events: none;
                font-family: system-ui, sans-serif; }
            #demo-caption small {display: block; color: #b3e8cd; font-size: 13px; font-weight: 700; letter-spacing: .10em;}
            #demo-caption strong {display: block; font-size: 27px; margin: 3px 0;}
            #demo-caption span {font-size: 17px; color: #f2faf5;}
        ''')
        page.evaluate('''() => {
            const box = document.createElement('aside'); box.id = 'demo-caption';
            for (const tag of ['small', 'strong', 'span']) box.append(document.createElement(tag));
            document.body.append(box);
        }''')
        for second, key, _ in cues:
            if not check:
                page.wait_for_timeout(max(0, (start + second - monotonic()) * 1000))
            page.evaluate('(parts) => [...document.querySelector("#demo-caption").children].forEach((el, i) => el.textContent = parts[i])', list(LABELS[key]))
            animate(page, key, archive_id, check)
        if not check:
            page.wait_for_timeout(max(0, (start + LENGTH - monotonic()) * 1000))
        video = page.video
    finally:
        context.close()
    return video.path() if video else None


def encode(video, audio, captions, directory):
    from imageio_ffmpeg import get_ffmpeg_exe

    path = directory / 'demonstration.mp4'
    command = [get_ffmpeg_exe(), '-hide_banner', '-loglevel', 'error', '-y', '-i', str(video)]
    if audio:
        command += ['-i', str(audio)]
    command += ['-i', str(captions), '-map', '0:v:0']
    if audio:
        command += ['-map', '1:a:0', '-c:a', 'aac', '-ar', '48000', '-b:a', '96k', '-af', 'loudnorm=I=-17:TP=-1.5:LRA=8']
    command += ['-map', f'{2 if audio else 1}:s:0', '-c:s', 'mov_text', '-metadata:s:s:0', 'language=eng', '-disposition:s:0', '0',
                '-c:v', 'libx264', '-preset', 'medium', '-crf', '20', '-pix_fmt', 'yuv420p', '-t', str(LENGTH),
                '-movflags', '+faststart', '-metadata', 'title=Smart Time Table Generator — Project Demonstration', str(path)]
    subprocess.run(command, check=True)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Rehearse all interactions and refresh README screenshots without a timed recording.')
    parser.add_argument('--browser', choices=('chrome', 'msedge', 'chromium'), default='chrome')
    parser.add_argument('--voice', default='Microsoft Zira Desktop')
    parser.add_argument('--no-narration', action='store_true', help='Keep selectable captions instead of Windows narration.')
    parser.add_argument('--scratch-dir', type=Path, default=None, help='Directory for the temporary recording store.')
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright
    from shutil import copyfile

    if not (ROOT / 'frontend/dist/index.html').is_file():
        parser.error('Build the frontend before recording.')
    cues = timeline()
    with TemporaryDirectory(prefix='timetable-demo-', dir=args.scratch_dir) as temporary:
        directory = Path(temporary)
        audio, durations = (None, {}) if args.no_narration else make_audio(cues, directory, args.voice)
        captions = directory / 'captions.srt'
        write_captions(cues, durations, captions)
        profiles, archive_id = stage_store(directory)
        with create_server(('127.0.0.1', 0), TimetableApplication(profiles), ROOT / 'frontend/dist') as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as playwright:
                    channel = None if args.browser == 'chromium' else args.browser
                    browser = playwright.chromium.launch(channel=channel)
                    try:
                        video = capture(browser, f'http://127.0.0.1:{server.server_port}', archive_id, directory, cues, check=args.check)
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                thread.join()
        if video:
            finished = encode(video, audio, captions, directory)
            copyfile(finished, DEMO / 'smartTimeTable-Demonstration.mp4')
            copyfile(captions, DEMO / 'captions.srt')
            print('Finished docs/demo/smartTimeTable-Demonstration.mp4', flush=True)


if __name__ == '__main__':
    main()
