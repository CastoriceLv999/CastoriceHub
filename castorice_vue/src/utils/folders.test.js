import test from 'node:test'
import assert from 'node:assert/strict'
import { MAX_FOLDERS, addFolder, filterFolders } from './folders.js'

test('adding a folder tidies the path and refuses the obvious mistakes', () => {
  assert.deepEqual(addFolder([], '  "D:\\资料\\报告"  '), { folders: ['D:\\资料\\报告'], error: '' })
  assert.deepEqual(addFolder(['D:\\资料'], 'E:/Projects').folders, ['D:\\资料', 'E:/Projects'])
  const refused = (folders, input) => {
    const result = addFolder(folders, input)
    assert.equal(result.folders, folders, input)
    return result.error
  }
  assert.equal(refused([], '   '), '请输入文件夹路径')
  assert.match(refused([], '\\\\server\\share'), /网络路径/)
  assert.match(refused([], 'relative\\folder'), /完整路径/)
  assert.match(refused([], 'D:\\'), /整个磁盘/)
  assert.match(refused([], 'D:'), /完整路径/)
  assert.equal(refused(['D:\\资料'], 'd:\\资料\\'), '这个文件夹已经授权')
  assert.equal(refused(['D:\\资料'], 'd:/资料/'), '这个文件夹已经授权')
  const full = Array.from({ length: MAX_FOLDERS }, (_, index) => `D:\\folder${index}`)
  assert.equal(MAX_FOLDERS, 1000)
  assert.match(refused(full, 'E:\\more'), /最多/)
})

test('a long folder list can be filtered by any part of the path', () => {
  const folders = ['D:\\资料\\报告', 'E:\\Projects\\Castorice', 'E:\\Projects\\Other\\docs']
  assert.deepEqual(filterFolders(folders, 'projects'), folders.slice(1))
  assert.deepEqual(filterFolders(folders, 'e:/projects/castorice'), [folders[1]])
  assert.deepEqual(filterFolders(folders, '报告'), [folders[0]])
  assert.equal(filterFolders(folders, '  '), folders)
  assert.deepEqual(filterFolders(folders, 'missing'), [])
})
